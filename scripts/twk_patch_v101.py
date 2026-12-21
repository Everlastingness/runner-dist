"""Patch tw-kasada-pow v1.0.1 twreg.py: dnshe mail, upload, transport retry."""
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


# niceidc short pool: request the dnshe category (Twitch-deliverable).
sub(
    '''        r = rq.post(f"{MAIL_API}/api/v1/short/addresses", json={}, timeout=8,
                    verify=False, proxies=nop)
''',
    '''        __cat = (os.getenv("SHORT_CATEGORY", "dnshe") or "").strip()
        __payload = {} if __cat.lower() == "auto" else {"category": __cat}
        r = rq.post(f"{MAIL_API}/api/v1/short/addresses", json=__payload, timeout=8,
                    verify=False, proxies=nop)
''',
)

# A dropped TLS connection must retry the account instead of killing the batch.
sub(
    "            rc = one_round(proxy, args.device, dev_full, args.tz)\n",
    """            try:
                rc = one_round(proxy, args.device, dev_full, args.tz)
            except Exception as e:
                print(f"[!] transport error, retry as account failure: {type(e).__name__}: {e}")
                rc = 9
""",
)

# A lost verification mail gets one fresh mailbox; only stop after two.
sub(
    "            if rc == 5:\n                break\n",
    "            if rc == 5 and i >= 2:\n                break\n",
)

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

# Upload each registered account before the success return.
sub(
    '''        return 0
    say(f"[x] Step2''',
    '''        print(f"[9] upload {'ok' if upload_account(username, PASSWORD, email, j2['access_token'], uid) else 'FAILED'}")
        return 0
    say(f"[x] Step2''',
)

p.write_text(s, encoding="utf-8")
print(f"patched {p}: {orig_len} -> {len(s)} bytes")
