"""
ShopGoodwill API client.
Original author: Scott Conway — https://github.com/scottmconway/shopgoodwill-scripts
"""

import base64
import datetime
import json
import logging
import os
import re
import time
import urllib.parse
from copy import deepcopy  # kept for any external callers
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from requests.cookies import RequestsCookieJar
from requests.exceptions import HTTPError
from requests.models import PreparedRequest, Response

from sgw_login_gate import (
    BLOCKED_MESSAGE,
    SgwLoginBlocked,
    raise_if_blocked,
    record_blocked,
    record_ok,
)

_SHIPPING_COST_PATTERN = re.compile(r"Shipping: \$(\d+\.\d+) \(.*\)<\/span>")
# Current CalculateShipping HTML is "Shipping: <span ...>$8.58 (GROUND...)</span>".
_SHIPPING_AMOUNT_PATTERN = re.compile(
    r"Shipping:\s*(?:<[^>]*>)?\s*\$(\d+\.\d+)",
    re.IGNORECASE,
)
_SGW_BUYERAPI_DOMAIN = "buyerapi.shopgoodwill.com"
_SESSION_TTL_SECONDS = 45 * 60
_SESSION_EXPIRY_SKEW_SECONDS = 120
# Match the current ShopGoodwill website client, not the 2012 script default.
SGW_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SGW_VERSION_URL = "https://shopgoodwill.com/version.json"
_FALLBACK_APP_VERSION = "6fc4349ae29e2ba5"
_APP_VERSION_TTL_SECONDS = 10 * 60
_app_version_cache = {"hash": None, "fetched_at": 0.0}
logger = logging.getLogger(__name__)


def sgw_browser_headers() -> Dict[str, str]:
    """Headers used by the current ShopGoodwill website login."""
    return {
        "User-Agent": SGW_USER_AGENT,
        "Accept": "application/json",
        "Origin": "https://shopgoodwill.com",
        "Referer": "https://shopgoodwill.com/signin",
    }


def current_app_version(session: Optional[requests.Session] = None) -> str:
    """Return the live ShopGoodwill frontend hash used as appVersion."""
    now = time.time()
    cached = _app_version_cache.get("hash")
    fetched_at = float(_app_version_cache.get("fetched_at") or 0)
    if cached and now - fetched_at < _APP_VERSION_TTL_SECONDS:
        return str(cached)

    getter = session.get if session is not None else requests.get
    try:
        response = getter(SGW_VERSION_URL, timeout=_DEFAULT_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        app_hash = str((data or {}).get("hash") or "").strip()
        if app_hash:
            _app_version_cache["hash"] = app_hash
            _app_version_cache["fetched_at"] = now
            return app_hash
    except Exception:
        logger.warning("Could not refresh ShopGoodwill appVersion", exc_info=True)

    if cached:
        return str(cached)
    return _FALLBACK_APP_VERSION


def session_ttl_seconds() -> int:
    raw = os.getenv("SGW_SESSION_TTL_SECONDS", str(_SESSION_TTL_SECONDS))
    try:
        return max(60, int(raw))
    except ValueError:
        return _SESSION_TTL_SECONDS


def jwt_expiry(token: str) -> Optional[float]:
    """Read a JWT exp claim without verifying the signature."""
    try:
        payload = token.split(".")[1]
        padded = payload + ("=" * (-len(payload) % 4))
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        exp = data.get("exp")
        return float(exp) if exp is not None else None
    except Exception:
        return None


def bidder_is_us(winner: Optional[str], username: str) -> bool:
    """Match a ShopGoodwill bidder string to our username.

    Masks sometimes keep the full length (s********n) and sometimes do not
    (SpecGood is shown as S****d). First and last characters are the signal
    SGW still exposes.
    """
    if not winner or not username:
        return False
    w, u = winner.strip().lower(), username.strip().lower()
    if not w or not u or w == u:
        return w == u and bool(w)
    if "*" not in w or w[0] != u[0] or w[-1] != u[-1]:
        return False
    if len(w) == len(u):
        return True
    middle = w[1:-1]
    return bool(middle) and set(middle) <= {"*"}

# Connect timeout, read timeout — never hang forever on SGW (critical for snipes)
_DEFAULT_TIMEOUT = (5, 20)


class TimeoutSession(requests.Session):
    """requests.Session that always applies a default timeout."""

    owner: Optional["Shopgoodwill"] = None

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", _DEFAULT_TIMEOUT)
        retried = bool(kwargs.pop("_sgw_retried", False))
        try:
            return super().request(*args, **kwargs)
        except HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            owner = self.owner
            if (
                status == 401
                and not retried
                and owner is not None
                and owner.can_relogin()
            ):
                owner.relogin()
                kwargs["_sgw_retried"] = True
                return self.request(*args, **kwargs)
            raise


class IgnoreBuyerApiCookieJar(RequestsCookieJar):
    def set_cookie(self, cookie, *args, **kwargs):
        if cookie.domain == _SGW_BUYERAPI_DOMAIN:
            return
        super().set_cookie(cookie, *args, **kwargs)


class Shopgoodwill:
    LOGIN_PAGE_URL = "https://shopgoodwill.com/signin"
    API_ROOT = "https://buyerapi.shopgoodwill.com/api"
    ENCRYPTION_INFO = {
        "key": b"6696D2E6F042FEC4D6E3F32AD541143B",
        "iv": b"0000000000000000",
        "block_size": 16,
    }
    FAVORITES_MAX_NOTE_LENGTH = 256
    INVALID_AUTH_MESSAGE = "The username or password are incorrect"

    def shopgoodwill_err_hook(self, res: Response, *args, **kwargs) -> None:
        res.raise_for_status()

    def __init__(self, auth_info: Optional[Dict] = None):
        # Bidder name this session acts as — used to recognize our own bids
        self.username: str = ((auth_info or {}).get("username") or "").strip().lower()
        self.shopgoodwill_session = TimeoutSession()
        self.shopgoodwill_session.owner = self
        self.shopgoodwill_session.cookies = IgnoreBuyerApiCookieJar()
        self.shopgoodwill_session.headers = sgw_browser_headers()
        self.shopgoodwill_session.hooks["response"] = self.shopgoodwill_err_hook
        # Password login must go to ShopGoodwill directly, not via HTTP(S)_PROXY.
        self.shopgoodwill_session.trust_env = False
        self.logged_in = False
        self._auth_info = dict(auth_info) if auth_info else None
        self._logging_in = False
        self.session_expires_at = 0.0

        if auth_info:
            access_token = auth_info.get("access_token", None)
            if access_token and self.access_token_is_valid(access_token):
                self.shopgoodwill_session.headers["Authorization"] = f"Bearer {access_token}"
                self._remember_session_expiry(access_token)
            else:
                if "encrypted_username" in auth_info and "encrypted_password" in auth_info:
                    self.login(auth_info["encrypted_username"], auth_info["encrypted_password"])
                elif "username" in auth_info and "password" in auth_info:
                    self.login(
                        self._encrypt_login_value(auth_info["username"]),
                        self._encrypt_login_value(auth_info["password"]),
                    )
                else:
                    raise Exception("Invalid auth_info provided!")
            self.logged_in = True

    def _encrypt_login_value(self, plaintext: str) -> str:
        padded = pad(plaintext.encode(), Shopgoodwill.ENCRYPTION_INFO["block_size"])
        cipher = AES.new(
            Shopgoodwill.ENCRYPTION_INFO["key"],
            AES.MODE_CBC,
            Shopgoodwill.ENCRYPTION_INFO["iv"],
        )
        ciphertext = cipher.encrypt(padded)
        return urllib.parse.quote(base64.b64encode(ciphertext))

    def access_token_is_valid(self, access_token: str) -> bool:
        self.logged_in = True
        self.shopgoodwill_session.headers["Authorization"] = f"Bearer {access_token}"
        try:
            self.shopgoodwill_session.post(Shopgoodwill.API_ROOT + "/SaveSearches/GetSaveSearches")
        except HTTPError as he:
            if he.response.status_code == 401:
                self.logged_in = False
                del self.shopgoodwill_session.headers["Authorization"]
                return False
            self.logged_in = False
            del self.shopgoodwill_session.headers["Authorization"]
            raise he
        self.logged_in = False
        del self.shopgoodwill_session.headers["Authorization"]
        return True

    def requires_auth(func):
        def inner(self, *args, **kwargs):
            if not self.logged_in:
                raise Exception("This function requires login to Shopgoodwill")
            return func(self, *args, **kwargs)
        return inner

    def can_relogin(self) -> bool:
        if self._logging_in or not self._auth_info:
            return False
        auth = self._auth_info
        return bool(
            (auth.get("username") and auth.get("password"))
            or (auth.get("encrypted_username") and auth.get("encrypted_password"))
        )

    def relogin(self) -> None:
        auth = self._auth_info or {}
        if auth.get("encrypted_username") and auth.get("encrypted_password"):
            self.login(auth["encrypted_username"], auth["encrypted_password"])
        elif auth.get("username") and auth.get("password"):
            self.login(
                self._encrypt_login_value(auth["username"]),
                self._encrypt_login_value(auth["password"]),
            )
        else:
            raise Exception("Invalid auth_info provided!")
        self.logged_in = True

    def _remember_session_expiry(self, token: Optional[str] = None) -> None:
        if not token:
            header = self.shopgoodwill_session.headers.get("Authorization") or ""
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        exp = jwt_expiry(token) if token else None
        if exp:
            self.session_expires_at = exp - _SESSION_EXPIRY_SKEW_SECONDS
        else:
            self.session_expires_at = time.time() + session_ttl_seconds()

    def login(self, username: str, password: str):
        raise_if_blocked()
        login_params = {
            "userName": username,
            "password": password,
            "remember": False,
            "browser": SGW_USER_AGENT.lower(),
            "appVersion": current_app_version(self.shopgoodwill_session),
        }
        self._logging_in = True
        self.shopgoodwill_session.hooks["response"] = None
        try:
            self.shopgoodwill_session.get(Shopgoodwill.LOGIN_PAGE_URL)
            self.shopgoodwill_session.hooks["response"] = self.shopgoodwill_err_hook
            try:
                res_json = self.shopgoodwill_session.post(
                    Shopgoodwill.API_ROOT + "/SignIn/Login", json=login_params
                ).json()
            except HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status == 403:
                    record_blocked()
                    raise SgwLoginBlocked(BLOCKED_MESSAGE) from e
                raise
            if res_json["message"] == Shopgoodwill.INVALID_AUTH_MESSAGE:
                raise Exception("Invalid credentials")
            token = res_json["accessToken"]
            self.shopgoodwill_session.headers["Authorization"] = f"Bearer {token}"
            self._remember_session_expiry(token)
            record_ok()
            logger.info("ShopGoodwill login succeeded")
            return True
        finally:
            self.shopgoodwill_session.hooks["response"] = self.shopgoodwill_err_hook
            self._logging_in = False

    @requires_auth
    def get_favorites(self, favorite_type: str = "open") -> Dict[int, Dict]:
        res = self.shopgoodwill_session.post(
            Shopgoodwill.API_ROOT + "/Favorite/GetAllFavoriteItemsByType",
            params={"Type": favorite_type},
            json={},
        )
        favorites = res.json()["data"]
        parsed_favorites = dict()
        if favorites is None:
            favorites = list()
        for favorite in favorites:
            parsed_favorites[int(favorite["itemId"])] = favorite
        return parsed_favorites

    @requires_auth
    def add_favorite(self, item_id: int, note: Optional[str] = None) -> None:
        self.shopgoodwill_session.get(
            f"{Shopgoodwill.API_ROOT}/Favorite/AddToFavorite",
            params={"itemId": item_id},
        )
        if note:
            self.add_favorite_note(item_id, note)

    @requires_auth
    def add_favorite_note(self, item_id: int, note: str) -> None:
        if len(note) > Shopgoodwill.FAVORITES_MAX_NOTE_LENGTH:
            note = note[:256]
        favorites = self.get_favorites()
        if item_id not in favorites:
            raise Exception(f"Item {item_id} not in user's favorites!")
        watchlist_id = favorites[item_id]["watchlistId"]
        self.shopgoodwill_session.post(
            f"{Shopgoodwill.API_ROOT}/Favorite/Save",
            json={"notes": note, "watchlistId": watchlist_id},
        )

    @requires_auth
    def remove_favorite(self, item_id: int) -> None:
        self.shopgoodwill_session.get(
            f"{Shopgoodwill.API_ROOT}/Favorite/RemoveFromFavorite",
            params={"itemId": item_id},
        )

    @requires_auth
    def place_bid(self, item_id: int, bid_amount: float, seller_id: int, quantity: int = 1) -> Dict:
        """Place a bid. Returns SGW's JSON body (success/failure is in status/message)."""
        bid_json = {
            "itemId": item_id,
            "bidAmount": "%.2f" % bid_amount,
            "sellerId": seller_id,
            "quantity": quantity,
        }
        bid_res = self.shopgoodwill_session.post(
            f"{Shopgoodwill.API_ROOT}/ItemBid/PlaceBid", json=bid_json
        ).json()
        # Possible bodies (from SGW / scottmconway notes):
        # - High bidder: message starts with "Bid Received! You are currently the high bidder..."
        # - Immediately outbid: "You have already been outbid..."
        # - Closed / too low: status=false + message
        return bid_res if isinstance(bid_res, dict) else {"raw": bid_res}

    @staticmethod
    def interpret_place_bid_response(res: Dict) -> Tuple[str, str]:
        """
        Classify a PlaceBid JSON body.
        Returns (outcome, detail) where outcome is:
          accepted | outbid | rejected | unknown
        """
        if not isinstance(res, dict):
            return "unknown", str(res)
        msg = str(res.get("message") or res.get("Message") or "").strip()
        status = res.get("status", res.get("Status"))
        msg_l = msg.lower()

        if status is False or status == "false":
            return "rejected", msg or "SGW returned status=false"

        if "bid received" in msg_l or "high bidder" in msg_l:
            return "accepted", msg or "High bidder"

        if "already been outbid" in msg_l or (
            "outbid" in msg_l and "bid received" not in msg_l
        ):
            return "outbid", msg or "Immediately outbid"

        if any(
            s in msg_l
            for s in (
                "too low",
                "minimum bid",
                "greater than",
                "at least",
                "higher than",
                "invalid bid",
                "must be",
                "auction has closed",
                "auction ended",
            )
        ):
            return "rejected", msg or "Bid rejected"

        # result codes sometimes used (e.g. -3 closed)
        result = res.get("result")
        if result is not None and result not in (0, "0", True, "true"):
            try:
                if int(result) < 0:
                    return "rejected", msg or f"result={result}"
            except (TypeError, ValueError):
                pass

        if msg:
            return "unknown", msg
        return "unknown", json.dumps(res)[:300]

    @staticmethod
    def _parse_mapped_cat_id(raw) -> Optional[int]:
        """Return a single scid from mappedCatId, or None for missing/multi-id promo values."""
        if raw is None:
            return None
        s = str(raw).strip()
        if not s or "," in s:
            return None
        try:
            return int(s)
        except (TypeError, ValueError):
            return None

    def _map_category_node(self, node: Dict) -> Optional[Dict]:
        """Map an SGW category node to {id, name, children?}."""
        name = (node.get("categoryName") or node.get("name") or "").strip()
        cat_id = self._parse_mapped_cat_id(node.get("mappedCatId"))
        if cat_id is None:
            cat_id = self._parse_mapped_cat_id(node.get("categoryId"))
        if not name or cat_id is None:
            return None
        children: List[Dict] = []
        for child in node.get("childCategories") or []:
            mapped = self._map_category_node(child)
            if mapped:
                children.append(mapped)
        children.sort(key=lambda c: c["name"].lower())
        out: Dict = {"id": cat_id, "name": name}
        if children:
            out["children"] = children
        return out

    def get_categories(self) -> List[Dict]:
        """Fetch SGW category tree (parents + subcategories) for filter UI / scids."""
        try:
            res = self.shopgoodwill_session.get(
                f"{Shopgoodwill.API_ROOT}/Category/GetAllCategoriesByPageType",
                params={"PageType": 0},
            )
            data = res.json().get("data") or []
            categories: List[Dict] = []
            for node in data if isinstance(data, list) else []:
                mapped = self._map_category_node(node)
                if mapped:
                    categories.append(mapped)
            if categories:
                return sorted(categories, key=lambda c: c["name"].lower())
        except Exception:
            pass

        # Fallback: flat top-level list (no subcategories)
        return [
            {"id": 1,   "name": "Antiques"},
            {"id": 15,  "name": "Art"},
            {"id": 336, "name": "Bath and Body"},
            {"id": 99,  "name": "Books"},
            {"id": 2208,"name": "Bulk"},
            {"id": 170, "name": "Cameras and Camcorders"},
            {"id": 10,  "name": "Clothing"},
            {"id": 4,   "name": "Collectibles"},
            {"id": 7,   "name": "Computers & Electronics"},
            {"id": 8,   "name": "Craft & Hobbies"},
            {"id": 195, "name": "For the Home"},
            {"id": 110, "name": "Games"},
            {"id": 14,  "name": "Glass"},
            {"id": 6,   "name": "Jewelry & Gemstones"},
            {"id": 113, "name": "Miscellaneous"},
            {"id": 13,  "name": "Musical Instruments"},
            {"id": 215, "name": "Office Supplies"},
            {"id": 34,  "name": "Pet Supplies"},
            {"id": 115, "name": "Religious Items"},
            {"id": 364, "name": "Science and Education"},
            {"id": 18,  "name": "Seasonal and Holiday"},
            {"id": 12,  "name": "Sports"},
            {"id": 20,  "name": "Table/Kitchenware"},
            {"id": 114, "name": "Tools"},
            {"id": 9,   "name": "Toys & Games"},
            {"id": 23,  "name": "Transportation"},
            {"id": 427, "name": "Travel/Luggage"},
            {"id": 468, "name": "Wedding"},
        ]

    def get_item_info(self, item_id: int, timeout: Optional[Tuple[float, float]] = None) -> Dict:
        kwargs: Dict = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self.shopgoodwill_session.get(
            f"{Shopgoodwill.API_ROOT}/itemDetail/GetItemDetailModelByItemId/{item_id}",
            **kwargs,
        ).json()

    def get_item_bid_info(self, item_id: int, timeout: Optional[Tuple[float, float]] = None) -> Dict:
        kwargs: Dict = {"params": {"itemId": item_id}}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return self.shopgoodwill_session.get(
            f"{Shopgoodwill.API_ROOT}/itemBid/ShowBidModal", **kwargs
        ).json()

    @requires_auth
    def get_open_orders(self) -> List[Dict]:
        """Return unpaid won items from the buyer's Open Orders page."""
        res = self.shopgoodwill_session.get(
            f"{Shopgoodwill.API_ROOT}/OpenOrders/GetOpenOrders"
        )
        data = res.json()
        return data.get("data", {}).get("orderItems", []) or []

    @requires_auth
    def get_shipped_orders(self) -> List[Dict]:
        """Return paid/shipped orders, grouped by order ID."""
        res = self.shopgoodwill_session.get(
            f"{Shopgoodwill.API_ROOT}/ShippedOrders/GetAll"
        )
        data = res.json()
        groups = data.get("data", {}).get("details", []) or []
        # Flatten groups into a single list of order items
        items = []
        for group in groups:
            for item in group.get("orderItems", []):
                items.append(item)
        return items

    def get_query_results(self, query_json: Dict, page_size: Optional[int] = 40) -> List[Dict]:
        """
        Search SGW using the Azure-backed ItemListingData endpoint (GET).
        The API caps results at ~80 items across pages; page_size is always 40 on the server side.

        Sort: sc=1 is EndTime. sd=false → ending soonest first; sd=true → ending later first.
        """
        search_text = urllib.parse.quote(query_json.get("searchText", "").replace('"', ""))
        # Category IDs: pass as comma-separated `scids` param (the correct SGW filter param)
        cat_ids: list = query_json.get("categoryId", [])
        scids_param = ",".join(str(c) for c in cat_ids) if cat_ids else ""
        # Default ending-soonest; callers may set sortDescending=True to reverse
        sort_desc = "true" if query_json.get("sortDescending") else "false"

        total_listings: List[Dict] = []
        page = 1
        max_pages = 10
        item_count = None

        while page <= max_pages:
            url = (
                f"{Shopgoodwill.API_ROOT}/Search/ItemListingData"
                f"?pn=0&cl=0&cids=&scids={scids_param}&p={page}&sc=1&sd={sort_desc}"
                f"&cid=0&sg=&st={search_text}"
            )
            query_res = self.shopgoodwill_session.get(url)
            data = query_res.json()
            search_results = data.get("searchResults", {})
            if not isinstance(search_results, dict):
                raise Exception("Unexpected response from ItemListingData")
            page_listings = search_results.get("items") or []
            if not page_listings:
                break
            total_listings += page_listings
            if item_count is None:
                item_count = search_results.get("itemCount") or 0
            if len(total_listings) >= item_count:
                break
            page += 1

        return total_listings

    def browse_category(self, scids: List[int], page: int = 1, page_size: int = 40) -> Dict:
        """Fetch a page of raw SGW items for a category without any filtering. Returns {items, total}."""
        scids_param = ",".join(str(c) for c in scids) if scids else ""
        url = (
            f"{Shopgoodwill.API_ROOT}/Search/ItemListingData"
            f"?pn=0&cl=0&cids=&scids={scids_param}&p={page}&sc=1&sd=false"
            f"&cid=0&sg=&st="
        )
        data = self.shopgoodwill_session.get(url).json()
        sr = data.get("searchResults", {})
        return {
            "items": sr.get("items") or [],
            "total": sr.get("itemCount") or 0,
        }

    def quote_item_shipping(
        self,
        item_id: int,
        zip_code: str,
        timeout: Optional[Tuple[float, float]] = None,
    ) -> Tuple[Optional[float], bool]:
        """Return (amount, weight_invalid).

        weight_invalid means ShopGoodwill refused the ZIP quote because the
        seller did not enter a package weight. Those listings often charge a
        flat rate, including the one-penny rate, on shippingPrice instead.
        """
        kwargs: Dict = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        resp = self.shopgoodwill_session.post(
            f"{Shopgoodwill.API_ROOT}/itemDetail/CalculateShipping",
            json={
                "itemId": item_id,
                "zipCode": zip_code,
                "country": "US",
                "province": None,
                "quantity": 1,
                "clientIP": "0.0.0.0",
            },
            **kwargs,
        )
        try:
            data = resp.json()
        except Exception:
            data = None
        if isinstance(data, dict):
            for key in ("shippingCost", "shippingPrice", "shipping", "totalShippingCost"):
                raw = data.get(key)
                if raw is None or raw == "":
                    continue
                try:
                    return float(raw), False
                except (TypeError, ValueError):
                    continue
        body = data if isinstance(data, str) else (resp.text or "")
        lower = body.lower()
        weight_invalid = (
            "package weight is missing" in lower or "package.weight.invalid" in lower
        )
        if "error calculating your shipping" in lower:
            return None, weight_invalid
        match = _SHIPPING_AMOUNT_PATTERN.search(body) or _SHIPPING_COST_PATTERN.search(body)
        if match:
            return float(match.group(1)), False
        return None, weight_invalid

    def get_item_shipping_estimate(
        self,
        item_id: int,
        zip_code: str,
        timeout: Optional[Tuple[float, float]] = None,
    ) -> Optional[float]:
        amount, _weight_invalid = self.quote_item_shipping(item_id, zip_code, timeout=timeout)
        return amount
