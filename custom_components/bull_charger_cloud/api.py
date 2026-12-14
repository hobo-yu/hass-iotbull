"""Bull Charger Cloud API client.

Implements the MosHome / iotbull CloudAPI with:
  - x-ca HMAC-SHA256 request signing
  - SMS-code login (mobile + verification code)  <-- the user-facing flow
  - token refresh
  - device discovery (pid / dn / iotId)
  - BLE key derivation: confirmRandom -> (BLE handshake cipher) -> confirmDevice

This is the "cloud/relay" half of the read path. The BLE half (talking to the
pile) stays on the ESPHome C3 node next to the charger; this client produces the
(random, key) pair that the C3 uses to decrypt the charger's data.

Based on the reverse-engineered protocol verified 2026-12-06, cross-checked
against the open-source `hass-iotbull` project.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from hashlib import md5, sha256
import hmac
import json
import logging
import os
from urllib.parse import parse_qsl, urlencode, urljoin

import aiohttp

from .const import (
    API_URL,
    APPKEY,
    APPSECRET,
    APP_VERSION,
    CLIENT_ID,
    CLIENT_SECRET,
    DEFAULT_DN,
    DEFAULT_IOT_ID,
    DEFAULT_PID,
    EP_CONFIRM_DEVICE,
    EP_CONFIRM_RANDOM,
    EP_DEVICES,
    EP_LOGIN_SMS,
    EP_REFRESH,
    EP_SEND_SMS,
    LOGIN_AES_KEY_B64,
)

_LOGGER = logging.getLogger(__name__)


class BullApiError(Exception):
    """Base error."""


class AuthenticationError(BullApiError):
    """Login failed or token rejected."""

    def __init__(
        self, message: str, code: int | None = None, needs_reauth: bool = False
    ) -> None:
        super().__init__(message)
        self.code = code
        # True when the access token is expired and a refresh was already tried
        # (or impossible), so the caller must start the config-entry reauth flow.
        self.needs_reauth = needs_reauth


class NetworkError(BullApiError):
    """Transport / malformed response."""


class CloudError(BullApiError):
    """Cloud returned a business error."""

    def __init__(self, operation: str, response: dict) -> None:
        super().__init__(
            f"{operation} rejected: code={response.get('code')}, "
            f"message={response.get('message')!r}"
        )
        self.operation = operation
        self.code = response.get("code")


def encrypt_sensitive_field(value: str) -> str:
    """AES-CBC encrypt a login field the way the MosHome client does.

    Fresh 16-byte IV prefixed to ciphertext, PKCS#7 padding, upper-case hex.
    Verified: decrypting the HAR value 58AAA8D1... yields '13800138000'.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    value = (value or "").strip()
    if not value:
        return value
    plain = value.encode("utf-8")
    pad = 16 - len(plain) % 16
    padded = plain + bytes([pad]) * pad
    iv = os.urandom(16)
    key = base64.b64decode(LOGIN_AES_KEY_B64)
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return (iv + enc.update(padded) + enc.finalize()).hex().upper()


class BullCloudApi:
    """Async client for the iotbull CloudAPI."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        access_token: str | None = None,
        refresh_token: str | None = None,
        pid: int = DEFAULT_PID,
        dn: str = DEFAULT_DN,
        iot_id: str = DEFAULT_IOT_ID,
    ) -> None:
        self.session = session
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.openid: str | None = None
        self.pid = int(pid)
        self.dn = dn.upper()
        self.iot_id = iot_id

    # ---------- signing ----------

    @staticmethod
    def _canonical_resource(path: str, form_params: dict | None) -> str:
        if not form_params:
            return path
        query = "&".join(
            f"{k}={v}" if v else k for k, v in sorted(form_params.items())
        )
        return f"{path}?{query}" if query else path

    @classmethod
    def _headers(
        cls,
        method: str,
        path: str,
        content_type: str,
        form_params: dict | None,
        body: str,
    ) -> dict[str, str]:
        now = datetime.now(timezone.utc)
        date = now.strftime("%a, %d %b %Y %H:%M:%S GMT")
        xca = {
            "x-ca-key": APPKEY,
            "x-ca-nonce": str(os.urandom(16).hex()),
            "x-ca-signature-method": "HmacSHA256",
            "x-ca-timestamp": str(int(now.timestamp() * 1000)),
        }
        canonical = "".join(f"{k}:{v}\n" for k, v in sorted(xca.items()))
        content_md5 = ""
        if body and not form_params:
            content_md5 = base64.b64encode(md5(body.encode()).digest()).decode()
        payload = (
            f"{method}\napplication/json; charset=utf-8\n{content_md5}\n"
            f"{content_type}\n{date}\n"
            f"{canonical}{cls._canonical_resource(path, form_params)}"
        )
        sig = base64.b64encode(
            hmac.new(APPSECRET, payload.encode(), sha256).digest()
        ).decode()
        headers = {
            "Host": "api.iotbull.com",
            "X-Ca-Key": APPKEY,
            "X-Ca-Nonce": xca["x-ca-nonce"],
            "X-Ca-Signature-Method": "HmacSHA256",
            "X-Ca-Timestamp": xca["x-ca-timestamp"],
            "X-Ca-Signature-Headers": ",".join(sorted(xca)),
            "X-Ca-Signature": sig,
            "CA_VERSION": "1",
            "Authorization": "Basic "
            + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode(),
            "X-App-Platform": "android",
            "X-App-Version": APP_VERSION,
            "User-Agent": "ALIYUN-ANDROID-DEMO",
            "Accept": "application/json; charset=utf-8",
            "Accept-Language": "zh-Hans;q=1, zh-Hant-CN;q=0.9, en-CN;q=0.8",
            "Date": date,
            "Content-Type": content_type,
        }
        if content_md5:
            headers["Content-Md5"] = content_md5
        return headers

    def _auth_headers(
        self,
        method: str,
        path: str,
        content_type: str,
        form_params: dict | None,
        body: str,
        *,
        use_bearer: bool = False,
        login_parameter: str | None = None,
    ) -> dict[str, str]:
        headers = self._headers(
            method, path, content_type, form_params, body
        )
        if use_bearer:
            if not self.access_token:
                raise AuthenticationError("no access token")
            headers["Authorization"] = f"Bearer {self.access_token}"
        if login_parameter:
            headers["login_parameter"] = login_parameter
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        content_type: str,
        body: str = "",
        *,
        form_params: dict | None = None,
        use_bearer: bool = False,
        login_parameter: str | None = None,
        _retried_on_9008: bool = False,
    ) -> dict:
        url = urljoin(API_URL, path)
        if form_params is None and content_type.startswith(
            "application/x-www-form-urlencoded"
        ):
            form_params = dict(parse_qsl(body, keep_blank_values=True))
        # For GET requests the form params travel in the URL query string (they
        # are already part of the x-ca canonical resource). Without them the
        # gateway returns HTTP 403 with an empty body.
        if method.upper() == "GET" and form_params:
            sep = "&" if "?" in url else "?"
            url = url + sep + urlencode(form_params)
        last_error: str = ""
        for attempt in range(3):
            # Re-sign on every retry: nonce/timestamp are single-use at the gateway.
            headers = self._auth_headers(
                method,
                path,
                content_type,
                form_params,
                body,
                use_bearer=use_bearer,
                login_parameter=login_parameter,
            )
            try:
                async with self.session.request(
                    method, url, headers=headers, data=body,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    text = await resp.text()
            except (aiohttp.ClientError, TimeoutError) as err:
                last_error = f"{method} {path}: {err}"
                if attempt < 2:
                    await asyncio.sleep(1 + attempt)
                    continue
                raise NetworkError(last_error) from err
            try:
                res = json.loads(text)
                break
            except json.JSONDecodeError:
                # Server occasionally returns an empty body / gateway error page.
                # Log a truncated sample and retry instead of failing immediately.
                last_error = f"invalid JSON from {path} (HTTP {resp.status}): {text[:160]!r}"
                _LOGGER.debug("retry %d/3: %s", attempt + 1, last_error)
                if attempt < 2:
                    await asyncio.sleep(1 + attempt)
                    continue
                raise NetworkError(last_error)
        if not isinstance(res, dict):
            raise NetworkError(f"unexpected response from {path}")
        # 9008 = session expired / please re-login. For bearer-authenticated
        # calls, refresh the access token once and retry transparently; if the
        # refresh fails (or a retry still sees 9008), the token is beyond repair
        # and the caller must start the config-entry reauth flow.
        if res.get("code") == 9008:
            if use_bearer and self.refresh_token and not _retried_on_9008:
                _LOGGER.debug("9008 on %s: refreshing access token once", path)
                try:
                    refreshed = await self.async_refresh_token()
                except AuthenticationError:
                    refreshed = False
                if refreshed:
                    return await self._request(
                        method,
                        path,
                        content_type,
                        body,
                        form_params=form_params,
                        use_bearer=use_bearer,
                        login_parameter=login_parameter,
                        _retried_on_9008=True,
                    )
            raise AuthenticationError(
                "session expired (9008)", code=9008, needs_reauth=use_bearer
            )
        return res

    # ---------- auth ----------

    async def async_send_sms(self, mobile: str) -> bool:
        """Request an SMS verification code for `mobile`."""
        enc_mobile = encrypt_sensitive_field(mobile)
        # query params are part of the canonical resource; pass them explicitly
        res = await self._request(
            "GET",
            EP_SEND_SMS,
            "application/x-www-form-urlencoded; charset=utf-8",
            "",
            form_params={"action": "login", "mobileNo": enc_mobile},
            login_parameter="APP_SMS",
        )
        _LOGGER.debug("send sms result: %s", {k: res.get(k) for k in ("code", "success", "message")})
        if not res.get("success"):
            raise CloudError("send_sms", res)
        return True

    async def async_login(self, mobile: str, sms_code: str) -> dict:
        """Log in with mobile + SMS code; store tokens; return result dict."""
        form = {
            "mobile": encrypt_sensitive_field(mobile),
            "smsCode": encrypt_sensitive_field(sms_code),
        }
        res = await self._request(
            "POST",
            EP_LOGIN_SMS,
            "application/x-www-form-urlencoded; charset=utf-8",
            urlencode(form),
            form_params=form,
            login_parameter="APP_SMS",
        )
        if not res.get("success"):
            raise AuthenticationError(
                f"login failed: code={res.get('code')} message={res.get('message')!r}",
                code=res.get("code"),
            )
        result = res["result"]
        self.access_token = result["access_token"]
        self.refresh_token = result.get("refresh_token")
        self.openid = str(result.get("openid", ""))
        return result

    async def async_refresh_token(self) -> bool:
        """Refresh access_token. Returns False if re-login is required."""
        if not self.refresh_token:
            return False
        body = json.dumps(
            {"refresh_token": self.refresh_token, "grant_type": "refresh_token"},
            separators=(",", ":"),
        )
        res = await self._request(
            "POST", EP_REFRESH, "application/json; charset=utf-8", body
        )
        if not res.get("success"):
            return False
        result = res.get("result") or {}
        self.access_token = result.get("access_token") or self.access_token
        self.refresh_token = result.get("refresh_token") or self.refresh_token
        return True

    # ---------- devices ----------

    async def async_get_devices(self) -> list[dict]:
        """Return charger devices discovered for this account."""
        res = await self._request(
            "GET",
            EP_DEVICES,
            "application/json; charset=utf-8",
            "",
            use_bearer=True,
        )
        if not res.get("success"):
            raise CloudError("get_devices", res)
        devices: list[dict] = []
        result = res.get("result")
        # Result shape varies: {"deviceList":[...]} or {"devices":[{"deviceList":[...]}]}
        candidates = []
        if isinstance(result, dict):
            if isinstance(result.get("deviceList"), list):
                candidates = result["deviceList"]
            elif isinstance(result.get("devices"), list):
                for group in result["devices"]:
                    if isinstance(group, dict) and isinstance(group.get("deviceList"), list):
                        candidates.extend(group["deviceList"])
        elif isinstance(result, list):
            candidates = result
        for info in candidates:
            if not isinstance(info, dict):
                continue
            product = info.get("product") if isinstance(info.get("product"), dict) else {}
            pid = product.get("globalProductId", info.get("pid"))
            try:
                pid_i = int(pid)
            except (TypeError, ValueError):
                continue
            dn = info.get("deviceName", info.get("dn"))
            if isinstance(dn, str) and len(dn) == 12 and pid_i:
                devices.append(
                    {
                        "pid": pid_i,
                        "dn": dn.upper(),
                        "iot_id": info.get("iotId", self.iot_id),
                        "name": info.get("name") or info.get("deviceNickName") or dn,
                    }
                )
        return devices

    # ---------- BLE key derivation (cloud half) ----------

    async def async_confirm_random(self) -> str:
        """Ask cloud for the 16-byte BLE challenge (also the AES IV)."""
        body = json.dumps(
            {"pid": str(self.pid), "dn": self.dn}, separators=(",", ":")
        )
        res = await self._request(
            "POST",
            EP_CONFIRM_RANDOM,
            "application/json; charset=utf-8",
            body,
            use_bearer=True,
        )
        if not res.get("success"):
            raise CloudError("confirmRandom", res)
        result = res.get("result")
        random_value = result.get("random") if isinstance(result, dict) else result
        if not isinstance(random_value, str) or len(random_value.encode()) != 16:
            raise CloudError("confirmRandom", {"message": "bad random", "code": -1})
        return random_value

    async def async_confirm_device(self, random_value: str, cipher: bytes) -> str:
        """Exchange (random, cipher) for the 16-byte AES key (32 hex chars)."""
        body = json.dumps(
            {
                "random": random_value,
                "pid": str(self.pid),
                "dn": self.dn,
                "cipher": cipher.hex().upper(),
            },
            separators=(",", ":"),
        )
        res = await self._request(
            "POST",
            EP_CONFIRM_DEVICE,
            "application/json; charset=utf-8",
            body,
            use_bearer=True,
        )
        if not res.get("success"):
            raise CloudError("confirmDevice", res)
        result = res.get("result")
        key = result.get("bleKey") if isinstance(result, dict) else result
        if not isinstance(key, str) or len(key) != 32:
            raise CloudError("confirmDevice", {"message": "no bleKey", "code": -1})
        try:
            bytes.fromhex(key)
        except ValueError as err:
            raise CloudError("confirmDevice", {"message": "non-hex key", "code": -1}) from err
        return key

    def serialization(self) -> dict:
        """Persist state into a config entry data dict."""
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "openid": self.openid,
            "pid": self.pid,
            "dn": self.dn,
            "iot_id": self.iot_id,
        }
