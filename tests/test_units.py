"""Pure unit tests — no network, no engine, no account creation."""

from __future__ import annotations

import json
import os
import random
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from twreg.config import DEFAULT_PROXY, Settings, resolve_proxy, split_egress_list
from twreg.egress import proxy_for_worker
from twreg.egress_manager import EgressManager
from twreg.cookies import build_cookies, cookies_for_export, random_password
from twreg.mail import MailClient, resolve_domain, seconds_to_next_minute
from twreg.profile import (random_birthday, random_email_prefix,
                           random_password_length, random_username)
from twreg.registration import birthday, register_one
from twreg.registration_chromium import register_one_chromium
from twreg.ruyi import (DEFAULT_ENDPOINTS, firefox_user_agent, load_endpoints,
                        resolve_firefox_version, shell_html)
from twreg.runner import AccountStore
from twreg.upload import AccountUploader
from twreg.vpngate import TWITCH_TEST_URLS, twitch_reachable
from twreg import iplist
from twreg.warp import (DEFAULT_H2_ENDPOINTS, build_usque_config, endpoint_host,
                        endpoint_ip, parse_endpoints, pick_endpoints, proxy_url)

from loguru import logger

logger.remove()

ROOT = Path(__file__).resolve().parents[1]


class ProxyTest(unittest.TestCase):
    def test_empty_uses_default(self):
        self.assertEqual(resolve_proxy(""), DEFAULT_PROXY)
        self.assertEqual(resolve_proxy(None), DEFAULT_PROXY)

    def test_direct_variants(self):
        for value in ("direct", "none", "-", "off", " OFF "):
            self.assertIsNone(resolve_proxy(value))

    def test_explicit_proxy_preserved(self):
        self.assertEqual(resolve_proxy("http://127.0.0.1:7897"), "http://127.0.0.1:7897")


class SettingsTest(unittest.TestCase):
    def test_defaults(self):
        s = Settings.from_env({})
        self.assertEqual(s.workers, 5)
        self.assertEqual(s.accounts_per_worker, 15)
        self.assertEqual(s.proxy, DEFAULT_PROXY)
        self.assertEqual(s.mail_domain, "")
        self.assertTrue(s.mail_short)
        self.assertEqual(s.mail_api_key, "tms_hAPEe5a5rlgTsMS_OA-PW4xHwcNoA2hP2BOJ_mlIGIg")
        self.assertEqual(s.mail_code_wait, 45)
        self.assertEqual(s.mail_resend_max, 3)
        self.assertEqual(s.max_concurrent_ctx, 3)
        self.assertTrue(s.profile_random)
        self.assertEqual(s.egress_rotate_after, 0)
        self.assertTrue(s.enable_upload)
        self.assertEqual(s.api_base_url, "http://47.98.228.129:5000")
        self.assertEqual(s.total_accounts, 75)

    def test_env_and_overrides(self):
        s = Settings.from_env(
            {"WORKERS": "2", "ACCOUNTS": "7", "PROXY_SERVER": "direct",
             "ENABLE_UPLOAD": "1", "PASSWORD_LEN": "20"},
            overrides={"workers": 1, "proxy": "http://10.0.0.1:7890"},
        )
        self.assertEqual(s.workers, 1)
        self.assertEqual(s.accounts_per_worker, 7)
        self.assertEqual(s.proxy, "http://10.0.0.1:7890")
        self.assertTrue(s.enable_upload)
        self.assertEqual(s.password_len, 20)

    def test_invalid_numbers_fall_back(self):
        s = Settings.from_env({"WORKERS": "abc", "ACCOUNTS": "0"})
        self.assertEqual(s.workers, 5)
        self.assertEqual(s.accounts_per_worker, 1)

    def test_api_base_override(self):
        s = Settings.from_env({"API_BASE_URL": "http://1.2.3.4:5000/"})
        self.assertEqual(s.api_base_url, "http://1.2.3.4:5000")

    def test_egress_list(self):
        s = Settings.from_env({"EGRESS_LIST": "socks5h://127.0.0.1:9001,"
                                             "http://127.0.0.1:7890" + chr(10) +
                                             "http://127.0.0.1:7891"})
        self.assertEqual(len(s.egress_list), 3)
        self.assertEqual(s.proxy, "socks5h://127.0.0.1:9001")
        self.assertEqual(proxy_for_worker(s, 3), "socks5h://127.0.0.1:9001")
        self.assertEqual(proxy_for_worker(s, 1), "http://127.0.0.1:7890")
        self.assertEqual(split_egress_list("a;b"), ("a", "b"))


class DomainTest(unittest.TestCase):
    def test_wildcard_generates_subdomain(self):
        domain = resolve_domain("*.minecraft.tw.cn")
        self.assertRegex(domain, r"^[0-9a-f]{10}\.minecraft\.tw\.cn$")

    def test_fixed_domain_preserved(self):
        self.assertEqual(resolve_domain("minecraft.tw.cn"), "minecraft.tw.cn")
        self.assertEqual(resolve_domain("logicstack.cloud"), "logicstack.cloud")


class PasswordTest(unittest.TestCase):
    def test_complexity_and_length(self):
        for _ in range(50):
            pwd = random_password(16)
            self.assertEqual(len(pwd), 16)
            self.assertTrue(any(c.islower() for c in pwd))
            self.assertTrue(any(c.isupper() for c in pwd))
            self.assertTrue(any(c.isdigit() for c in pwd))
            self.assertTrue(any(c in "!@#$%^&*" for c in pwd))

    def test_minimum_length(self):
        self.assertEqual(len(random_password(8)), 8)


class CookieTest(unittest.TestCase):
    def test_full_cookie_set(self):
        cookies = build_cookies("token123", "42", "tester")
        self.assertEqual(len(cookies), 8)
        names = {c["name"] for c in cookies}
        self.assertEqual(names, {"auth-token", "twilight-user", "api_token", "unique_id",
                                 "unique_id_durable", "server_session_id",
                                 "twitch.lohp.countryCode", "experiment_overrides"})
        self.assertTrue(all(c["domain"] == ".twitch.tv" for c in cookies))
        auth = next(c for c in cookies if c["name"] == "auth-token")
        self.assertTrue(auth["httpOnly"])
        twilight = json.loads(next(c for c in cookies if c["name"] == "twilight-user")["value"])
        self.assertEqual(twilight["authToken"], "token123")
        self.assertEqual(twilight["id"], 42)
        self.assertEqual(twilight["login"], "tester")

    def test_export_is_compact_json(self):
        raw = cookies_for_export(build_cookies("t", 1, "u"))
        self.assertNotIn(" ", raw)
        self.assertEqual(len(json.loads(raw)), 8)


class EndpointTest(unittest.TestCase):
    def test_repo_configure_json(self):
        endpoints = load_endpoints(ROOT / "configure.json")
        self.assertEqual(len(endpoints), 4)
        self.assertIn("protected_register", json.dumps(endpoints))

    def test_missing_file_falls_back(self):
        self.assertEqual(load_endpoints(ROOT / "nope.json"), DEFAULT_ENDPOINTS)

    def test_shell_html_embeds_pjs_and_endpoints(self):
        html = shell_html("https://example/p.js", DEFAULT_ENDPOINTS)
        self.assertIn("https://example/p.js", html)
        self.assertIn("KPSDK.configure", html)
        self.assertIn("protected_register", html)


class MailClientTest(unittest.TestCase):
    def test_seconds_to_next_minute(self):
        self.assertEqual(seconds_to_next_minute(0.0), 60.0)
        self.assertEqual(seconds_to_next_minute(153.0), 27.0)
        self.assertEqual(seconds_to_next_minute(59.5), 1.0)

    @patch.object(requests.Session, "post")
    def test_create_uses_scoped_endpoint_and_key(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {
            "email": "twabc@deadbeef00.minecraft.tw.cn",
            "token": "mail-token",
        }
        post.return_value = response
        client = MailClient("https://mail.niceidc.cn", "*.minecraft.tw.cn", "tms_test", short_api=False)
        email, token = client.create_address("tw", "*.minecraft.tw.cn")
        self.assertEqual(token, "mail-token")
        self.assertTrue(email.endswith(".minecraft.tw.cn"))
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith("/api/v1/api/temp-addresses"))
        self.assertEqual(kwargs["headers"]["X-API-Key"], "tms_test")
        self.assertTrue(kwargs["json"]["domain"].endswith(".minecraft.tw.cn"))

    @patch.object(requests.Session, "post")
    def test_create_without_key_uses_public_endpoint(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {"email": "a@b", "token": "t"}
        post.return_value = response
        client = MailClient("https://mail.niceidc.cn", "*.minecraft.tw.cn", "", short_api=False)
        client.create_address("tw", "*.minecraft.tw.cn")
        self.assertTrue(post.call_args[0][0].endswith("/api/v1/addresses"))

    @patch.object(requests.Session, "post")
    def test_short_create_uses_empty_body(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {
            "email": "twabc@abcd12.home64.de",
            "token": "short-token",
            "domain": "abcd12.home64.de",
        }
        post.return_value = response
        client = MailClient("https://mail.minecraft.fashion", "*.olsbvgq.shop",
                            "tms_test", short_api=True)
        email, token = client.create_address("tw")
        self.assertEqual(email, "twabc@abcd12.home64.de")
        self.assertEqual(token, "short-token")
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith("/api/v1/short/addresses"))
        self.assertEqual(kwargs["json"], {})
        self.assertIsNone(kwargs["headers"])

    @patch.dict(os.environ, {"SHORT_CATEGORY": ""})
    @patch.object(requests.Session, "post")
    def test_short_niceidc_defaults_to_dnshe_category(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {"email": "a@cege.ccwu.cc", "token": "t"}
        post.return_value = response
        client = MailClient("https://mail.niceidc.cn", "", "tms_test", short_api=True)
        self.assertEqual(client.create_address(), ("a@cege.ccwu.cc", "t"))
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith("/api/v1/short/addresses"))
        self.assertEqual(kwargs["json"], {"category": "dnshe"})

    @patch.dict(os.environ, {"SHORT_CATEGORY": "auto"})
    @patch.object(requests.Session, "post")
    def test_short_niceidc_category_auto_disables(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {"email": "a@b.c", "token": "t"}
        post.return_value = response
        client = MailClient("https://mail.niceidc.cn", "", "tms_test", short_api=True)
        client.create_address()
        args, kwargs = post.call_args
        self.assertEqual(kwargs["json"], {})

    def test_short_hosts(self):
        self.assertTrue(MailClient("https://mail.niceidc.cn", "", "tms_test",
                                   short_api=True)._short())
        self.assertTrue(MailClient("https://mail.minecraft.fashion", "", "tms_test",
                                   short_api=True)._short())
        self.assertFalse(MailClient("https://outlook.tw", "outlook.tw",
                                    short_api=True)._short())

    @patch("twreg.mail.seconds_to_next_minute", return_value=27.0)
    @patch("twreg.mail.time.sleep")
    @patch.object(requests.Session, "post")
    def test_short_429_aligns_to_next_minute(self, post, sleep, _boundary):
        limited = Mock(status_code=429, headers={}, text="quota_exhausted")
        limited.json.return_value = {
            "detail": {"code": "quota_exhausted", "retry_after": 55}}
        ok = Mock(status_code=200)
        ok.json.return_value = {"email": "a@b.c", "token": "t"}
        post.side_effect = [limited, ok]
        client = MailClient("https://mail.minecraft.fashion", "*.olsbvgq.shop",
                            "tms_test", short_api=True)
        self.assertEqual(client.create_address(), ("a@b.c", "t"))
        waited = sleep.call_args[0][0]
        self.assertGreaterEqual(waited, 27.5)
        self.assertLessEqual(waited, 28.5)

    @patch.object(MailClient, "_get")
    def test_short_wait_code_fetches_detail(self, get):
        def fake_get(url, **kwargs):
            if "/emails/em1" in url:
                return {"subject": "Twitch", "body_plain": "code 654321"}
            return {"emails": [{"id": "em1", "subject": "Twitch",
                                "received_at": "2026-11-26T15:00:00.000Z"}]}
        get.side_effect = fake_get
        client = MailClient("https://mail.minecraft.fashion", "*.olsbvgq.shop",
                            "tms_test", poll_interval=0.01, short_api=True)
        self.assertEqual(client.wait_code("short-token", 2), "654321")

    @patch.object(MailClient, "_get")
    def test_wait_code_prefers_latest_received(self, get):
        get.return_value = {"emails": [
            {"subject": "111111 – 旧验证码",
             "received_at": "2026-11-24T15:55:00.000Z"},
            {"subject": "222222 – 新验证码",
             "received_at": "2026-11-24T15:55:20.000Z"},
        ]}
        client = MailClient("https://mail.niceidc.cn", "*.minecraft.tw.cn", "tms_test",
                            poll_interval=0.01)
        self.assertEqual(client.wait_code("mail-token", 2), "222222")


class ProfileTest(unittest.TestCase):
    def test_username_rules(self):
        for _ in range(200):
            name = random_username()
            self.assertRegex(name, r"^[a-z][a-z0-9_]{3,24}$")
            self.assertFalse(name.endswith("_"))

    def test_email_prefix(self):
        for _ in range(100):
            self.assertRegex(random_email_prefix(), r"^[a-z][a-z0-9]{5,9}$")

    def test_birthday_range(self):
        for _ in range(100):
            b = random_birthday()
            self.assertTrue(1 <= b["day"] <= 28)
            self.assertTrue(1 <= b["month"] <= 12)
            self.assertTrue(1988 <= b["year"] <= 2007)
            self.assertTrue(b["isOver18"])

    def test_password_length(self):
        for _ in range(100):
            self.assertTrue(13 <= random_password_length() <= 18)


class FakeSession:
    def __init__(self):
        self.payloads = []

    def register(self, payload, timeout=60):
        self.payloads.append(json.loads(json.dumps(payload)))
        if len(self.payloads) == 1:
            return {"status": 202, "body": json.dumps({"error_code": 2026})}
        return {"status": 200, "body": json.dumps({"access_token": "tok",
                                                   "userID": 12345})}


class FakeMail:
    def create_address(self, prefix, domain):
        return f"{prefix}@x.minecraft.tw.cn", "mail-token"

    def wait_code(self, token, timeout):
        return "123456"


class RegistrationTest(unittest.TestCase):
    def test_random_profile_used(self):
        session, mail = FakeSession(), FakeMail()
        result = register_one(session, mail, 1, profile_random=True)
        self.assertEqual(result["status"], "success")
        payload = session.payloads[0]
        local = payload["email"].split("@")[0]
        self.assertNotEqual(payload["username"], local)
        self.assertTrue(13 <= len(payload["password"]) <= 18)
        self.assertTrue(1988 <= payload["birthday"]["year"] <= 2007)
        self.assertIn("email_verification_code", session.payloads[1])
        self.assertEqual(len(result["cookies"]), 8)

    def test_fixed_profile_when_disabled(self):
        session, mail = FakeSession(), FakeMail()
        result = register_one(session, mail, 1, prefix="tw", password_len=16,
                              profile_random=False)
        self.assertEqual(result["status"], "success")
        payload = session.payloads[0]
        self.assertEqual(payload["email"].split("@")[0], "tw")
        self.assertEqual(payload["birthday"]["year"], 1995)
        self.assertEqual(len(payload["password"]), 16)


class FingerprintTest(unittest.TestCase):
    def test_resolve_version(self):
        self.assertEqual(resolve_firefox_version("159"), "159")
        self.assertIsNone(resolve_firefox_version("0"))
        self.assertIsNone(resolve_firefox_version("auto"))
        self.assertEqual(resolve_firefox_version(159), "159")

    def test_user_agent_matches_version(self):
        ua = firefox_user_agent("159")
        self.assertIn("rv:159.0", ua)
        self.assertIn("Firefox/159.0", ua)

    @patch.dict("os.environ", {"RUYIJS_FIREFOX": "158"})
    def test_env_default(self):
        self.assertEqual(resolve_firefox_version(), "158")


class ChromiumResendTest(unittest.TestCase):
    class Session:
        def __init__(self):
            self.payloads = []

        def new_page(self):
            return None

        def open_signup(self):
            return True

        def register(self, payload, timeout=60):
            self.payloads.append(dict(payload))
            if "email_verification_code" in payload:
                return {"status": 200, "body": {"access_token": "tok", "userID": 7}}
            return {"status": 422, "body": {"error_code": 2026}}

    class Mail:
        def __init__(self):
            self.polls = 0

        def create_address(self, prefix, domain):
            return f"{prefix}test@x.minecraft.tw.cn", "mail-token"

        def wait_code(self, token, timeout):
            self.polls += 1
            return "123456" if self.polls >= 2 else None

    def test_resend_then_register(self):
        session, mail = self.Session(), self.Mail()
        result = register_one_chromium(
            session, mail, 1, prefix="tw", domain="*.minecraft.tw.cn",
            code_wait=1, resend_max=2, timeout=30,
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(session.payloads), 3)  # step1 + resend + step2
        self.assertNotIn("email_verification_code", session.payloads[0])
        self.assertNotIn("email_verification_code", session.payloads[1])
        self.assertEqual(session.payloads[2]["email_verification_code"], "123456")


class WarpPoolTest(unittest.TestCase):
    CONFIG = {
        "private_key": "private-key==",
        "endpoint_v4": "162.159.193.10",
        "endpoint_v6": "2606:4700:110:8a1d::2",
        "endpoint_h2_v4": "162.159.198.2",
        "endpoint_h2_v6": "",
        "endpoint_pub_key": "public-key==",
        "id": "device-id",
        "access_token": "token",
        "ipv4": "172.16.0.2",
        "ipv6": "2606:4700:110:8a1d::2",
    }

    def test_parse_and_label(self):
        pool = parse_endpoints("US=162.159.192.1:2408,JP=162.159.193.1:2408; 1.1.1.1:500")
        self.assertEqual(len(pool), 3)
        self.assertEqual(endpoint_host(pool[0]), "162.159.192.1:2408")
        self.assertEqual(endpoint_host(pool[2]), "1.1.1.1:500")

    def test_endpoint_ip(self):
        self.assertEqual(endpoint_ip("US=1.2.3.4:2408"), "1.2.3.4")
        self.assertEqual(endpoint_ip("1.2.3.4"), "1.2.3.4")
        self.assertEqual(endpoint_ip("[2606:4700::1]:443"), "2606:4700::1")
        self.assertEqual(endpoint_ip("2606:4700::1"), "2606:4700::1")

    def test_pick_is_distinct_and_bounded(self):
        pool = [f"10.0.0.{i}:2408" for i in range(6)]
        picked = pick_endpoints(pool, 4, random.Random(7))
        self.assertEqual(len(picked), 4)
        self.assertEqual(len(set(picked)), 4)
        self.assertTrue(set(picked).issubset(set(pool)))

    def test_pick_more_than_pool(self):
        pool = ["a:1", "b:2"]
        self.assertEqual(sorted(pick_endpoints(pool, 10)), ["a:1", "b:2"])

    def test_build_usque_config_quic(self):
        updated = build_usque_config(self.CONFIG, "US=188.114.96.1:2408", "quic")
        self.assertEqual(updated["endpoint_v4"], "188.114.96.1")
        self.assertEqual(updated["endpoint_h2_v4"], "162.159.198.2")
        self.assertEqual(self.CONFIG["endpoint_v4"], "162.159.193.10")

    def test_build_usque_config_http2(self):
        updated = build_usque_config(self.CONFIG, "162.159.198.3", "http2")
        self.assertEqual(updated["endpoint_h2_v4"], "162.159.198.3")
        self.assertEqual(updated["endpoint_v4"], "162.159.193.10")

    def test_build_usque_config_rejects_bad_endpoint(self):
        with self.assertRaises(ValueError):
            build_usque_config(self.CONFIG, "not-an-ip", "quic")

    def test_proxy_url(self):
        self.assertEqual(proxy_url(), "http://127.0.0.1:25345")
        self.assertEqual(proxy_url("127.0.0.1", 9000), "http://127.0.0.1:9000")

    def test_work_paths_are_absolute(self):
        from twreg.warp import WarpEgress
        egress = WarpEgress(work_dir=Path(".warp-test"))
        self.assertTrue(egress.work_dir.is_absolute())
        self.assertTrue(egress.usque.is_absolute())
        self.assertEqual(egress.usque.parent, egress.bin_dir)
        self.assertEqual(len(egress.endpoints), 12)

    def test_http2_default_pool(self):
        from twreg.warp import WarpEgress
        egress = WarpEgress(work_dir=Path(".warp-test"), transport="http2")
        self.assertEqual(egress.endpoints, DEFAULT_H2_ENDPOINTS)
        self.assertEqual(egress.transport, "http2")

    def test_trace_reports_proxy_errors(self):
        from twreg.warp import WarpEgress
        egress = WarpEgress(work_dir=Path(".warp-test"), http_port=1)
        self.assertIsNone(egress._trace())
        self.assertTrue(egress.last_probe_error)
        self.assertNotIn("unexpected keyword argument", egress.last_probe_error)

class UploadTest(unittest.TestCase):
    URL = "http://47.98.228.129:5000"

    def _uploader(self):
        return AccountUploader(self.URL, "token123", "w1")

    @patch.object(requests.Session, "post")
    def test_upload_payload_and_headers(self, post):
        response = Mock(status_code=200)
        response.json.return_value = {"code": 0, "message": "success"}
        post.return_value = response
        ok = self._uploader().upload("u", "p", "e@x.com", "tok", "[{}]")
        self.assertTrue(ok)
        args, kwargs = post.call_args
        self.assertTrue(args[0].endswith("/api/accounts/upload"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer token123")
        self.assertEqual(kwargs["headers"]["X-Worker-Id"], "w1")
        self.assertEqual(kwargs["json"]["username"], "u")
        self.assertEqual(kwargs["json"]["auth_token"], "tok")
        self.assertEqual(kwargs["json"]["cookies"], "[{}]")

    @patch.object(requests.Session, "post")
    def test_upload_401_does_not_retry(self, post):
        response = Mock(status_code=401)
        response.json.return_value = {"detail": "invalid token"}
        post.return_value = response
        self.assertFalse(self._uploader().upload("u", "p", "e", "t", "[]"))
        self.assertEqual(post.call_count, 1)

    @patch.object(requests.Session, "post")
    def test_upload_retries_5xx(self, post):
        bad = Mock(status_code=500)
        bad.json.return_value = {"code": 500}
        good = Mock(status_code=200)
        good.json.return_value = {"code": 0}
        post.side_effect = [bad, good]
        with patch("twreg.upload.time.sleep"):
            self.assertTrue(self._uploader().upload("u", "p", "e", "t", "[]"))
        self.assertEqual(post.call_count, 2)

    @patch.object(requests.Session, "post")
    def test_heartbeat_public(self, post):
        response = Mock(status_code=200)
        response.content = b"{}"
        response.json.return_value = {"code": 0, "data": {"worker_name": "w1"}}
        post.return_value = response
        self.assertTrue(self._uploader().heartbeat())
        self.assertTrue(post.call_args[0][0].endswith("/api/workers/heartbeat"))


class EgressManagerTest(unittest.TestCase):
    def test_prepare_prefers_warp(self):
        m = EgressManager(Settings())
        with patch.object(m, "_try_warp", return_value=True) as warp,                 patch.object(m, "_try_vpngate") as vpn:
            self.assertTrue(m.prepare())
            warp.assert_called_once()
            vpn.assert_not_called()
            self.assertEqual(m.mode, "none")  # mocked starter did not set mode

    def test_after_warp_picks_one_provider_only(self):
        m = EgressManager(Settings.from_env({"VPNGATE_ENABLED": "1"}))
        with patch.object(m, "_try_warp", return_value=False),                 patch.object(m, "_try_vpngate", return_value=True) as vpn,                 patch.object(m, "_try_ur") as ur,                 patch("twreg.egress_manager.random.choice", return_value="vpngate"):
            self.assertTrue(m.prepare())
            vpn.assert_called_once()
            ur.assert_not_called()

    def test_vpngate_rotates_only_at_shared_five(self):
        m = EgressManager(Settings())
        m.mode = "vpngate"
        m.current_node = {"ip": "1.2.3.4"}
        with patch.object(m, "_rotate_vpngate_node",
                          return_value=(True, None)) as rot:
            for _ in range(4):
                self.assertTrue(m.rotate(1, status="kpsdk_reject")[0])
            rot.assert_not_called()
            self.assertTrue(m.rotate(2, status="kpsdk_reject")[0])
            rot.assert_called_once()

    def test_warp_switches_only_at_shared_five(self):
        m = EgressManager(Settings())
        m.mode = "warp"
        m.warp_proxy = "http://127.0.0.1:7890"
        with patch.object(m, "_switch_after_warp",
                          return_value=(True, None)) as switch:
            for _ in range(4):
                self.assertTrue(m.rotate(1, status="kpsdk_reject")[0])
            switch.assert_not_called()
            self.assertTrue(m.rotate(2, status="kpsdk_reject")[0])
            switch.assert_called_once()

    def test_shared_breaker_after_five_5025(self):
        m = EgressManager(Settings())
        m.mode = "direct"
        for _ in range(4):
            self.assertTrue(m.rotate(1, status="kpsdk_reject")[0])
        ok, proxy = m.rotate(2, status="kpsdk_reject")
        self.assertFalse(ok)
        self.assertIsNone(proxy)
        self.assertTrue(m.should_stop())
        self.assertEqual(m.mode, "direct")  # direct never switches nodes

    def test_success_resets_shared_5025_streak(self):
        m = EgressManager(Settings())
        m.mode = "direct"
        for _ in range(4):
            m.rotate(1, status="kpsdk_reject")
        m.note_success()
        for _ in range(4):
            self.assertTrue(m.rotate(1, status="kpsdk_reject")[0])
        self.assertFalse(m.should_stop())


class IpListTest(unittest.TestCase):
    def setUp(self):
        self.now = iplist._now()

    def test_five_failures_blacklist_48h(self):
        state = iplist._empty()
        for index in range(4):
            self.assertFalse(iplist.record_failure(state, "1.2.3.4", self.now)[0])
        self.assertTrue(iplist.record_failure(state, "1.2.3.4", self.now)[0])
        self.assertTrue(iplist.is_blocked(state, "1.2.3.4", self.now))
        self.assertFalse(
            iplist.is_blocked(state, "1.2.3.4",
                              self.now + iplist._dt.timedelta(hours=49)))

    def test_whitelist_blocks_blacklisting(self):
        state = iplist._empty()
        iplist.record_success(state, "5.6.7.8", self.now)
        for _ in range(7):
            became, reason = iplist.record_failure(state, "5.6.7.8", self.now)
            self.assertFalse(became)
            self.assertEqual(reason, "whitelisted")
        self.assertFalse(iplist.is_blocked(state, "5.6.7.8", self.now))

    def test_filter_nodes_skips_only_active_blacklist(self):
        state = iplist._empty()
        iplist.record_success(state, "5.6.7.8", self.now)
        for _ in range(5):
            iplist.record_failure(state, "1.2.3.4", self.now)
        nodes = [{"ip": "1.2.3.4"}, {"ip": "5.6.7.8"}, {"ip": "9.9.9.9"}]
        kept, skipped = iplist.filter_nodes(nodes, state)
        self.assertEqual([n["ip"] for n in kept], ["5.6.7.8", "9.9.9.9"])
        self.assertEqual(skipped, 1)

    def test_success_removes_blacklist(self):
        state = iplist._empty()
        for _ in range(5):
            iplist.record_failure(state, "1.2.3.4", self.now)
        self.assertTrue(iplist.is_blocked(state, "1.2.3.4", self.now))
        iplist.record_success(state, "1.2.3.4", self.now)
        self.assertFalse(iplist.is_blocked(state, "1.2.3.4", self.now))


class VpnGateTest(unittest.TestCase):
    @patch("twreg.vpngate.requests.get")
    def test_twitch_reachable_falls_through_to_signup(self, get):
        get.side_effect = [
            Mock(status_code=502, close=Mock()),
            Mock(status_code=200, close=Mock()),
        ]
        ok, detail = twitch_reachable(5)
        self.assertTrue(ok)
        self.assertIn(TWITCH_TEST_URLS[1], detail)
        self.assertIn("200", detail)

    @patch("twreg.vpngate.requests.get")
    def test_twitch_reachable_reports_every_url_on_failure(self, get):
        get.return_value = Mock(status_code=502, close=Mock())
        ok, detail = twitch_reachable(5)
        self.assertFalse(ok)
        for url in TWITCH_TEST_URLS:
            self.assertIn(url, detail)



class BatchTest(unittest.TestCase):
    def test_progress_written_atomically(self):
        from batch_run import write_progress
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "logs" / "progress.json"
            write_progress(path, {"status": "running", "success": 1})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["success"], 1)


class MiscTest(unittest.TestCase):
    def test_birthday_fixed(self):
        self.assertEqual(birthday()["year"], 1995)
        self.assertTrue(birthday()["isOver18"])

    def test_account_store_appends(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AccountStore(Path(tmp), stamp="test")
            store.save({"username": "u1", "password": "p1", "access_token": "t1"})
            store.save({"username": "u2", "password": "p2", "access_token": "t2"})
            lines = store.path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["u1:p1 t1", "u2:p2 t2"])


if __name__ == "__main__":
    unittest.main()
