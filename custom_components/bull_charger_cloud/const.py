"""Constants for the Bull Charger Cloud (token/key broker) integration."""

from homeassistant.const import Platform

DOMAIN = "bull_charger_cloud"

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]

# MosHome / iotbull CloudAPI application credentials embedded in the official
# Android client (NOT user credentials). Verified 2026-12-06 from HAR capture.
API_URL = "https://api.iotbull.com"
APPKEY = "2037288812025"
APPSECRET = b"XxNjYxonJBt6DskF368fdjLEQZC9ziMeLOZPf"
CLIENT_ID = "paascloudclientuic"
CLIENT_SECRET = "paascloudClientSecret"
APP_VERSION = "5.1.13"
LOGIN_AES_KEY_B64 = "cjJ2R1dCQTNRQVJOblJsUg=="

# Endpoints
EP_SEND_SMS = "/mos/uic/v2/auth/code/sms"       # GET  ?action=login&mobileNo=<enc>
EP_LOGIN_SMS = "/mos/uic/v2/auth/mobile"        # POST form: mobile=<enc>&smsCode=<enc>
EP_REFRESH = "/mos/uic/v1/auth/token"           # POST json: refresh_token, grant_type
EP_DEVICES = "/v2/home/devices"                 # GET  Bearer
EP_CONFIRM_RANDOM = "/mos/ble/v1/confirmRandom"  # POST json: pid, dn
EP_CONFIRM_DEVICE = "/mos/ble/v1/confirmDevice"  # POST json: random, pid, dn, cipher

# Services
SERVICE_REFRESH_KEY = "refresh_key"

# Config keys
CONF_MOBILE = "mobile"
CONF_SMS_CODE = "sms_code"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_OPENID = "openid"
CONF_IOT_ID = "iot_id"
CONF_PID = "pid"
CONF_DN = "dn"
CONF_BLE_KEY = "ble_key"
CONF_IV = "iv"
CONF_ESPHOME_NODE = "esphome_node"   # HA slug of the target ESPHome node (e.g. bull_c3)

DEFAULT_ESPHOME_NODE = "bull_c3"

# Default target device placeholders — users pick their own device in the config flow
DEFAULT_PID = 354  # Bull charger product id
DEFAULT_DN = ""
DEFAULT_IOT_ID = ""
DEFAULT_MAC = ""
