"""Shared 12306 endpoint and request constants; no login-service dependency."""

BASE_URL = "https://kyfw.12306.cn"

PASSPORT_URL = "https://kyfw.12306.cn/passport"

QR_CREATE_URL = f"{PASSPORT_URL}/web/create-qr64"

QR_CHECK_URL = f"{PASSPORT_URL}/web/checkqr"

PASSWORD_CHECK_URL = f"{PASSPORT_URL}/web/checkLoginVerify"

PASSWORD_LOGIN_URL = f"{PASSPORT_URL}/web/login"

SLIDE_PASSCODE_URL = f"{PASSPORT_URL}/web/slide-passcode"

SMS_CODE_URL = f"{PASSPORT_URL}/web/getMessageCode"

UAMTK_URL = f"{PASSPORT_URL}/web/auth/uamtk"

UAMAUTHCLIENT_URL = f"{BASE_URL}/otn/uamauthclient"

USER_INFO_URL = f"{BASE_URL}/otn/index/initMy12306Api"

APP_ID = "otn"

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'Accept-Encoding': 'gzip, deflate, br',
    'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
    'Origin': 'https://kyfw.12306.cn',
    'Referer': 'https://kyfw.12306.cn/otn/resources/login.html',
    'X-Requested-With': 'XMLHttpRequest',
}
