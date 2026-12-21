"""Make tw-kasada-pow's batch loop survive transient failures and upload results."""
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
orig_len = len(s)


def sub(old: str, new: str) -> None:
    global s
    if old not in s:
        raise SystemExit(f"anchor not found: {old[:80]!r}")
    s = s.replace(old, new, 1)


# A dropped TLS connection (WARP exit reset) must retry the account instead of
# killing the remaining slots.
sub(
    """            rc = one_round(args.proxy, args.device, dev_full, args.tz)\n""",
    """            try:
                rc = one_round(args.proxy, args.device, dev_full, args.tz)
            except Exception as e:
                print(f"[!] transport error, retry as account failure: {type(e).__name__}: {e}")
                rc = 9
""",
)

# A lost verification mail should get one fresh mailbox; only stop after a
# second consecutive timeout.
sub(
    """            if rc == 5:
                break
""",
    """            if rc == 5 and i >= 2:
                break
""",
)

# Bound the code wait so one lost mail cannot consume four minutes.
sub(
    """    code_v = fetch_code(token)
""",
    """    code_v = fetch_code(token, timeout=int(os.getenv("KG_CODE_TIMEOUT", "90")))
""",
)

# The list endpoint sometimes omits the body. Fall back to the detail endpoint
# once per message id, same as the long-running runner does.
old_fetch = r'''def fetch_code(token, timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            d = rq.get(f"{MAIL_API}/api/v1/short/{token}/emails",
                       params={"page": 1, "per_page": 50}, timeout=15, verify=False).json()
            for m in d.get("emails", []):
                for txt in (m.get("subject") or "", m.get("body") or "", m.get("body_plain") or ""):
                    codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", txt)
                    if codes:
                        return codes[0]
        except Exception:
            pass
        time.sleep(1.5)
    return None
'''
new_fetch = r'''def fetch_code(token, timeout=240):
    t0 = time.time()
    seen = set()
    while time.time() - t0 < timeout:
        try:
            d = rq.get(f"{MAIL_API}/api/v1/short/{token}/emails",
                       params={"page": 1, "per_page": 50}, timeout=15, verify=False).json()
            for m in d.get("emails", []):
                for txt in (m.get("subject") or "", m.get("body") or "", m.get("body_plain") or ""):
                    codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", txt)
                    if codes:
                        return codes[0]
                mid = str(m.get("id") or "")
                if mid and mid not in seen:
                    seen.add(mid)
                    try:
                        dd = rq.get(f"{MAIL_API}/api/v1/short/{token}/emails/{mid}",
                                    timeout=15, verify=False).json()
                        for txt in (dd.get("subject") or "", dd.get("body_plain") or "",
                                    dd.get("body_html") or "", dd.get("body") or ""):
                            codes = re.findall(r"(?<!\d)(\d{6})(?!\d)", txt)
                            if codes:
                                return codes[0]
                    except Exception:
                        pass
        except Exception:
            pass
        time.sleep(1.5)
    return None
'''
sub(old_fetch, new_fetch)

# niceidc's auto queue now hands out Dynu domains Twitch cannot deliver to;
# pin the dnshe category unless the caller explicitly opts out.
old_mail = '            r = rq.post(f"{MAIL_API}/api/v1/short/addresses", json={}, timeout=20, verify=False)'
new_mail = ('            r = rq.post(f"{MAIL_API}/api/v1/short/addresses", '
            'json=({} if (os.getenv("SHORT_CATEGORY", "dnshe") or "").lower() == "auto" '
            'else {"category": os.getenv("SHORT_CATEGORY", "dnshe")}), timeout=20, verify=False)')
if old_mail in s:
    s = s.replace(old_mail, new_mail, 1)

UPLOAD_FUNC = r'''
API_BASE = os.getenv("TWREG_API_BASE", "http://47.98.228.129:5000").rstrip("/")
API_TOKEN = os.getenv("TWREG_API_TOKEN", "8a7ad0008e53b02fbfe04c87751234c8")
UPLOAD_WORKER = os.getenv("WORKER_NAME", "reg_worker_twk")


def upload_account(username, password, email, token, uid):
    def hx(n=16):
        return secrets.token_hex(n)

    twilight = json.dumps({"authToken": token, "id": int(uid), "login": username,
                           "displayName": username, "roles": {"isStaff": False},
                           "version": 2}, separators=(",", ":"))
    values = [("auth-token", token), ("twilight-user", twilight),
              ("api_token", f"twilight.{hx()}"), ("unique_id", hx()),
              ("unique_id_durable", hx()), ("server_session_id", hx()),
              ("twitch.lohp.countryCode", "HK"),
              ("experiment_overrides", json.dumps({"experiments": {}, "disabled": []},
                                                  separators=(",", ":")))]
    cookies = [{"name": n, "value": v, "domain": ".twitch.tv", "path": "/",
                "secure": True, "httpOnly": n == "auth-token"} for n, v in values]
    payload = {"username": username, "password": password, "email": email,
               "auth_token": token,
               "cookies": json.dumps(cookies, ensure_ascii=False, separators=(",", ":"))}
    headers = {"Authorization": f"Bearer {API_TOKEN}", "X-Worker-Id": UPLOAD_WORKER,
               "Content-Type": "application/json"}
    for _ in range(3):
        try:
            r = rq.post(f"{API_BASE}/api/accounts/upload", json=payload,
                        headers=headers, timeout=20)
            if r.status_code == 200 and r.json().get("code") == 0:
                return True
            print(f"[!] upload HTTP {r.status_code} {r.text[:120]}")
        except Exception as e:
            print(f"[!] upload error {type(e).__name__}: {e}")
        time.sleep(2)
    return False
'''
sub("\ndef one_round(proxy, tag, dev, tz):\n",
    UPLOAD_FUNC + "\ndef one_round(proxy, tag, dev, tz):\n")

sub(
    '''        return 0
    print(f"[x] Step2''',
    '''        print(f"[9] upload {'ok' if upload_account(username, PASSWORD, email, j2['access_token'], uid) else 'FAILED'}")
        return 0
    print(f"[x] Step2''',
)

p.write_text(s, encoding="utf-8")
print(f"patched {p}: {orig_len} -> {len(s)} bytes")
