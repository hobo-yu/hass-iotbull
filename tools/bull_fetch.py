#!/usr/bin/env python3
"""公牛充电桩独立取数工具 —— 换账号后验证/获取电压电流的完整流程。

用法（CLI，全部可交互）：
    python3 bull_fetch.py --mobile 13800138000            # 发验证码
    python3 bull_fetch.py --mobile 13800138000 --code <验证码> --ble-serial /dev/cu.wchusbserial140

流程：手机号+验证码登录 -> confirmRandom -> BLE 握手拿 cipher -> confirmDevice
      -> 加密读 0x0209 -> AES-CBC 解密 -> 打印电压/电流/功率/温度

依赖：pip install aiohttp cryptography pycryptodome bumble grpcio
BLE 通道二选一：
  (a) --ble-serial /dev/cu.xxx  : 接 ESP32 HCI 桥（Bumble 直驱，需桩在旁）
  (b) --cipher <HEX>            : 手动给 cipher（桩旁抓包得到的 03 11 应答），无需 BLE
  (c) --key <HEX> --iv <ASCII>  : 直接用缓存 key/IV（完全离线，最快）

安全：仅用于读取你自己合法持有的设备。token/key 不落盘日志。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import json
import os
import struct
import sys
from datetime import datetime, timezone
from hashlib import md5, sha256
import hmac
from urllib.parse import parse_qsl, urlencode, urljoin

try:
    import aiohttp
except ImportError:
    sys.exit("需要 aiohttp: pip install aiohttp")
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

API_URL = "https://api.iotbull.com"
APPKEY = "2037288812025"
APPSECRET = b"XxNjYxonJBt6DskF368fdjLEQZC9ziMeLOZPf"
CLIENT_ID = "paascloudclientuic"
CLIENT_SECRET = "paascloudClientSecret"
APP_VERSION = "5.1.13"
LOGIN_AES_KEY = base64.b64decode("cjJ2R1dCQTNRQVJOblJsUg==")
BASIC = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()


def enc_field(value: str) -> str:
    value = (value or "").strip()
    pad = 16 - len(value.encode()) % 16
    plain = value.encode() + bytes([pad]) * pad
    iv = os.urandom(16)
    e = Cipher(algorithms.AES(LOGIN_AES_KEY), modes.CBC(iv)).encryptor()
    return (iv + e.update(plain) + e.finalize()).hex().upper()


def canonical_resource(path: str, form: dict | None) -> str:
    if not form:
        return path
    q = "&".join(f"{k}={v}" if v else k for k, v in sorted(form.items()))
    return f"{path}?{q}" if q else path


def make_headers(method, path, content_type, form, body, *, bearer=False, login_parameter=None):
    now = datetime.now(timezone.utc)
    date = now.strftime("%a, %d %b %Y %H:%M:%S GMT")
    xca = {
        "x-ca-key": APPKEY,
        "x-ca-nonce": os.urandom(16).hex(),
        "x-ca-signature-method": "HmacSHA256",
        "x-ca-timestamp": str(int(now.timestamp() * 1000)),
    }
    canonical = "".join(f"{k}:{v}\n" for k, v in sorted(xca.items()))
    cm = "" if not body or form else base64.b64encode(md5(body.encode()).digest()).decode()
    payload = (
        f"{method}\napplication/json; charset=utf-8\n{cm}\n{content_type}\n{date}\n"
        f"{canonical}{canonical_resource(path, form)}"
    )
    sig = base64.b64encode(hmac.new(APPSECRET, payload.encode(), sha256).digest()).decode()
    h = {
        "Host": "api.iotbull.com", "X-Ca-Key": APPKEY,
        "X-Ca-Nonce": xca["x-ca-nonce"], "X-Ca-Signature-Method": "HmacSHA256",
        "X-Ca-Timestamp": xca["x-ca-timestamp"],
        "X-Ca-Signature-Headers": ",".join(sorted(xca)),
        "X-Ca-Signature": sig, "CA_VERSION": "1",
        "Authorization": BASIC, "X-App-Platform": "android",
        "X-App-Version": APP_VERSION, "User-Agent": "ALIYUN-ANDROID-DEMO",
        "Accept": "application/json; charset=utf-8", "Date": date,
        "Content-Type": content_type,
    }
    if cm:
        h["Content-Md5"] = cm
    if bearer:
        h["Authorization"] = f"Bearer {bearer}" if isinstance(bearer, str) else bearer
    if login_parameter:
        h["login_parameter"] = login_parameter
    return h


class Cloud:
    def __init__(self, session, token=None, pid=354, dn="AABBCCDDEEFF"):
        self.s = session
        self.token = token
        self.pid = pid
        self.dn = dn

    async def req(self, method, path, ctype="application/json; charset=utf-8", body="",
                  form=None, bearer=False, login_parameter=None):
        if form is None and ctype.startswith("application/x-www-form-urlencoded"):
            form = dict(parse_qsl(body, keep_blank_values=True))
        h = make_headers(method, path, ctype, form, body, bearer=bearer, login_parameter=login_parameter)
        async with self.s.request(method, urljoin(API_URL, path), headers=h,
                                  data=body, timeout=aiohttp.ClientTimeout(total=20)) as r:
            res = await r.json(content_type=None)
        if res.get("code") == 9008:
            raise RuntimeError("token 已失效，请重新用验证码登录")
        return res

    async def send_sms(self, mobile):
        form = {"action": "login", "mobileNo": enc_field(mobile)}
        return await self.req("GET", "/mos/uic/v2/auth/code/sms",
                              "application/x-www-form-urlencoded; charset=utf-8",
                              form=form, login_parameter="APP_SMS")

    async def login(self, mobile, code):
        form = {"mobile": enc_field(mobile), "smsCode": enc_field(code)}
        res = await self.req("POST", "/mos/uic/v2/auth/mobile",
                             "application/x-www-form-urlencoded; charset=utf-8",
                             urlencode(form), form=form, login_parameter="APP_SMS")
        if not res.get("success"):
            raise RuntimeError(f"登录失败: code={res.get('code')} {res.get('message')}")
        self.token = res["result"]["access_token"]
        return res["result"]

    async def confirm_random(self):
        body = json.dumps({"pid": str(self.pid), "dn": self.dn}, separators=(",", ":"))
        res = await self.req("POST", "/mos/ble/v1/confirmRandom", body=body, bearer=self.token)
        if not res.get("success"):
            raise RuntimeError(f"confirmRandom 失败: {res}")
        r = res["result"]
        return r.get("random") if isinstance(r, dict) else r

    async def confirm_device(self, random_value, cipher: bytes):
        body = json.dumps({"random": random_value, "pid": str(self.pid), "dn": self.dn,
                           "cipher": cipher.hex().upper()}, separators=(",", ":"))
        res = await self.req("POST", "/mos/ble/v1/confirmDevice", body=body, bearer=self.token)
        if not res.get("success"):
            raise RuntimeError(f"confirmDevice 失败: {res}")
        r = res["result"]
        return r.get("bleKey") if isinstance(r, dict) else r


def aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    e = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return e.update(data) + e.finalize()


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    out = d.update(data) + d.finalize()
    p = out[-1]
    if 1 <= p <= 16 and out[-p:] == bytes([p]) * p:
        out = out[:-p]
    return out


async def ble_handshake_and_read(serial: str, random_value: str, key: bytes | None):
    """Use Bumble over an ESP32 HCI bridge: handshake, and if key given, read 0x0209."""
    import bumble.logging
    bumble.logging.setup_basic_logging("ERROR")
    from bumble.device import Device, Peer
    from bumble.transport import open_transport
    from bumble import hci

    pile = hci.Address("AA:BB:CC:DD:EE:FF", hci.AddressType.PUBLIC_DEVICE)  # 换成你桩的 MAC
    async with await open_transport(f"serial:{serial},460800") as (src, sink):
        dev = Device.with_hci("BullFetch", "F0:F1:F2:F3:F4:F5", src, sink)
        await dev.power_on()
        conn = await asyncio.wait_for(dev.connect(pile), timeout=20)
        await asyncio.sleep(0.8)
        peer = Peer(conn)
        await asyncio.wait_for(peer.discover_services(), timeout=10)
        wc = nc = None
        for svc in peer.services:
            await svc.discover_characteristics()
            for ch in svc.characteristics:
                if ch.handle == 0x0016:
                    wc = ch
                if ch.handle == 0x001D:
                    nc = ch
        if not wc or not nc:
            raise RuntimeError("未找到 GATT handle 0x0016/0x001D")
        notes = []
        await peer.subscribe(nc, lambda v: notes.append(bytes(v)))
        await asyncio.sleep(0.3)

        async def send(tag, b, wait=1.2):
            await peer.write_value(wc, b, with_response=True)
            print(f"  TX {tag}: {b.hex()}")
            await asyncio.sleep(wait)

        await send("auth_random", bytes((0x03, 0x10, 0x00, 16)) + random_value.encode(), 1.5)
        cipher = None
        for n in notes:
            if len(n) >= 5 and n[1] == 0x11:
                cipher = n[4:20]
        print(f"  cipher from pile: {cipher.hex() if cipher else None}")
        await send("auth_result", bytes.fromhex("0412000100"))
        if not key:
            try:
                await conn.disconnect()
            except Exception:
                pass
            return cipher, None

        iv = random_value.encode()
        inner = bytes((0x41, 0xD0, 0x12, 0x07, 0x01, 0x09, 0x02))
        ct = aes_cbc_encrypt(key, iv, inner)
        req = bytes((0x11, 0x02, 0x00, len(inner))) + ct
        notes.clear()
        await peer.write_value(wc, req, with_response=True)
        await asyncio.sleep(4)
        assembled = b""
        for n in notes:
            if len(n) < 4 or n[1] != 0x03:
                continue
            enc = bool(n[0] & 0x10)
            payload = n[4:]
            if enc:
                payload = aes_cbc_decrypt(key, iv, payload)[: n[3]]
            assembled += payload
        try:
            await conn.disconnect()
        except Exception:
            pass
        # find <I7f> structure
        for off in range(0, max(0, len(assembled) - 32 + 1)):
            chunk = assembled[off:off + 32]
            if chunk[0] != 0x41:
                continue
            vals = struct.unpack("<I7f", chunk[7:7 + 32] if len(chunk) >= 39 else chunk[:32])
            if 150 < vals[1] < 300:
                return cipher, vals
        return cipher, None


async def main():
    ap = argparse.ArgumentParser(description="公牛充电桩独立取数工具")
    ap.add_argument("--mobile", help="手机号")
    ap.add_argument("--code", help="短信验证码（提供则直接登录）")
    ap.add_argument("--token", help="已有 access_token（跳过登录）")
    ap.add_argument("--pid", type=int, default=354)
    ap.add_argument("--dn", default="AABBCCDDEEFF")
    ap.add_argument("--ble-serial", help="ESP32 HCI 桥串口，如 /dev/cu.wchusbserial140")
    ap.add_argument("--cipher", help="手动指定 cipher（HEX，来自 03 11 应答）")
    ap.add_argument("--key", help="缓存 AES key（32 位 HEX）")
    ap.add_argument("--iv", help="缓存 IV（16 字节 ASCII）")
    args = ap.parse_args()

    iv = args.iv
    key = bytes.fromhex(args.key) if args.key else None
    cipher = bytes.fromhex(args.cipher) if args.cipher else None

    async with aiohttp.ClientSession() as session:
        cloud = Cloud(session, token=args.token, pid=args.pid, dn=args.dn)

        # --- login if needed ---
        if not cloud.token and not (key and iv):
            if not args.mobile:
                args.mobile = input("手机号: ").strip()
            if not args.code:
                print("→ 请求发送验证码...")
                res = await cloud.send_sms(args.mobile)
                print(f"  发送结果: code={res.get('code')} success={res.get('success')}")
                args.code = input("短信验证码: ").strip()
            print("→ 登录...")
            cloud.login_result = await cloud.login(args.mobile, args.code)
            print(f"  ✅ 登录成功 openid={cloud.login_result.get('openid')}")

        # --- offline cached key path ---
        if key and iv:
            print("→ 使用缓存 key/IV（离线）BLE 读取...")
            _, vals = await ble_handshake_and_read(args.ble_serial, iv, key)
            if vals:
                print(f"  >>> 电压={vals[1]:.2f}V 电流={vals[2]:.3f}A 功率={vals[3]:.2f}kW "
                      f"电量={vals[4]:.3f}kWh 温度={vals[5]:.1f}/{vals[6]:.1f}/{vals[7]:.1f}℃")
            else:
                print("  ❌ 未解析到数据，检查 key/IV 是否匹配该桩")
            return

        # --- cloud key derivation path ---
        print("→ confirmRandom...")
        random_value = await cloud.confirm_random()
        print(f"  random(IV) = {random_value}")

        if not cipher:
            if not args.ble_serial:
                ap.error("需要 --ble-serial（桩旁）或 --cipher（手动提供）来拿 cipher")
            print("→ BLE 握手拿 cipher...")
            cipher, _ = await ble_handshake_and_read(args.ble_serial, random_value, None)
        print(f"  cipher = {cipher.hex()}")

        print("→ confirmDevice 换 key...")
        key_hex = await cloud.confirm_device(random_value, cipher)
        print(f"  ✅ BLE KEY = {key_hex}")
        key = bytes.fromhex(key_hex)
        iv = random_value

        if args.ble_serial:
            print("→ BLE 加密读 0x0209...")
            _, vals = await ble_handshake_and_read(args.ble_serial, iv, key)
            if vals:
                print(f"  >>> 电压={vals[1]:.2f}V 电流={vals[2]:.3f}A 功率={vals[3]:.2f}kW "
                      f"电量={vals[4]:.3f}kWh 温度={vals[5]:.1f}/{vals[6]:.1f}/{vals[7]:.1f}℃")
        else:
            print(f"  (无 BLE 串口，停止。下次可带 --key {key_hex} --iv '{iv}' --ble-serial xxx 离线读取)")


if __name__ == "__main__":
    asyncio.run(main())
