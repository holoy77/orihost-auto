#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import os
import random
import re
import socket
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlparse

from curl_cffi import requests

PANEL_URL = "https://panel.orihost.com"
SERVER_ID = "52ae35e7"
RENEWAL_MAX = 21
MIN_WAIT_SECONDS = 25

REMEMBER_COOKIE_NAME = "remember_web_59ba36addc2b2f9401580f014c7f58ea4e30989d"
REMEMBER_TOKEN = os.environ.get("ORI_COOKIE", "").strip()
TG_BOT = os.environ.get("TG_BOT", "").strip()
HY2_URI = os.environ.get("HY2_URI", "").strip()

LOCAL_PROXY_HOST = "127.0.0.1"
LOCAL_PROXY_PORT = 10808
SINGBOX_CONFIG_PATH = "singbox_config.json"

TG_ID, TG_TOKEN = TG_BOT.split(",", 1) if "," in TG_BOT else (None, None)


def build_singbox_config(hy2_uri: str) -> dict:
    parsed = urlparse(hy2_uri)
    if parsed.scheme not in ("hy2", "hysteria2"):
        raise ValueError(f"不支持的协议: {parsed.scheme}，请提供 hysteria2:// 或 hy2:// 链接")

    server = parsed.hostname
    if not server:
        raise ValueError("HY2 链接中缺少服务器地址")

    port = parsed.port or 443

    if parsed.username and parsed.password:
        password = f"{unquote(parsed.username)}:{unquote(parsed.password)}"
    elif parsed.username:
        password = unquote(parsed.username)
    else:
        password = ""

    params = parse_qs(parsed.query)

    def get_param(key: str, default: str = "") -> str:
        values = params.get(key)
        return values[0].strip() if values else default

    sni = get_param("sni") or server
    insecure_val = (get_param("insecure") or get_param("allowInsecure")).lower()
    insecure = insecure_val in ("1", "true", "yes")

    tls_config = {
        "enabled": True,
        "server_name": sni,
        "insecure": insecure,
    }

    alpn = get_param("alpn")
    if alpn:
        tls_config["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]

    outbound = {
        "type": "hysteria2",
        "tag": "proxy",
        "server": server,
        "password": password,
        "tls": tls_config,
    }

    mport = get_param("mport")
    if mport:
        port_ranges = []
        for seg in mport.split(","):
            seg = seg.strip()
            if "-" in seg:
                port_ranges.append(seg.replace("-", ":"))
            elif seg.isdigit():
                port_ranges.append(f"{seg}:{seg}")
        if port_ranges:
            outbound["server_ports"] = port_ranges
        else:
            outbound["server_port"] = port
    else:
        outbound["server_port"] = port

    obfs_type = get_param("obfs")
    obfs_password = get_param("obfs-password")
    if obfs_type and obfs_type.lower() != "none":
        outbound["obfs"] = {
            "type": obfs_type,
            "password": obfs_password,
        }

    up_mbps = re.sub(r"\D", "", get_param("upmbps"))
    down_mbps = re.sub(r"\D", "", get_param("downmbps"))
    if up_mbps:
        outbound["up_mbps"] = int(up_mbps)
    if down_mbps:
        outbound["down_mbps"] = int(down_mbps)

    return {
        "log": {"level": "warn"},
        "dns": {
            "servers": [{"tag": "local-dns", "type": "local"}]
        },
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": LOCAL_PROXY_HOST,
                "listen_port": LOCAL_PROXY_PORT,
            }
        ],
        "outbounds": [outbound],
        "route": {
            "default_domain_resolver": "local-dns",
            "final": "proxy",
        },
    }


def start_singbox(hy2_uri: str) -> subprocess.Popen:
    config = build_singbox_config(hy2_uri)
    with open(SINGBOX_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)

    print("🌐 正在启动 sing-box (HY2 流量转发)...")
    proc = subprocess.Popen(
        ["sing-box", "run", "-c", SINGBOX_CONFIG_PATH],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    for _ in range(20):
        if proc.poll() is not None:
            _, stderr = proc.communicate()
            raise RuntimeError(f"sing-box 启动失败:\n{stderr}")
        try:
            with socket.create_connection((LOCAL_PROXY_HOST, LOCAL_PROXY_PORT), timeout=0.5):
                print(f"✅ sing-box 已就绪，本地代理监听于 {LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}")
                return proc
        except OSError:
            time.sleep(0.5)

    proc.terminate()
    raise TimeoutError("sing-box 启动超时，本地代理端口未就绪")


def stop_singbox(proc: subprocess.Popen | None):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        print("🛑 sing-box 已停止")

    if os.path.exists(SINGBOX_CONFIG_PATH):
        try:
            os.remove(SINGBOX_CONFIG_PATH)
        except OSError:
            pass


def send_tg(msg, proxies=None):
    if not TG_ID or not TG_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_ID, "text": msg},
            proxies=proxies,
            timeout=10,
            impersonate="chrome120",
        )
    except Exception:
        pass


def apply_cookies(s, raw_cookie: str):
    if ";" in raw_cookie or raw_cookie.startswith("remember_web_") or "pterodactyl_session=" in raw_cookie:
        for part in raw_cookie.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                s.cookies.set(k.strip(), v.strip(), domain="panel.orihost.com", path="/")
    else:
        s.cookies.set(
            REMEMBER_COOKIE_NAME,
            raw_cookie,
            domain="panel.orihost.com",
            path="/",
        )


def make_session(token, proxies):
    s = requests.Session(impersonate="chrome120")

    if proxies:
        s.proxies.update(proxies)

    s.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })

    apply_cookies(s, token)

    for attempt in range(1, 6):
        try:
            r = s.get(f"{PANEL_URL}/dashboard", timeout=20, allow_redirects=True)
            if "/auth/login" in str(r.url):
                raise RuntimeError("❌ ORI_COOKIE 已失效或格式错误（被重定向至登录页），请重新获取并更新 Secret")

            if r.status_code == 403 and ("just a moment" in r.text.lower() or "cloudflare" in r.text.lower()):
                print(f"⚠️ 第 {attempt} 次访问触发 Cloudflare 403 拦截")
                time.sleep(2)
                continue

            xsrf = s.cookies.get("XSRF-TOKEN")
            if xsrf:
                return s, urllib.parse.unquote(xsrf)

            print(f"⚠️ 第 {attempt} 次未获取到 XSRF-TOKEN (HTTP {r.status_code}, URL: {r.url})")
            time.sleep(2)
        except RuntimeError:
            raise
        except Exception as e:
            print(f"⚠️ 第 {attempt} 次请求异常: {e}")
            time.sleep(2)

    raise Exception("❌ XSRF失败（请检查 HY2 节点是否被 Cloudflare 拦截或网络连通性）")


def build_headers(xsrf):
    return {
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-XSRF-TOKEN": xsrf,
        "Referer": f"{PANEL_URL}/server/{SERVER_ID}",
    }


def refresh_xsrf(s):
    try:
        r = s.get(f"{PANEL_URL}/dashboard", timeout=10, allow_redirects=True)
        if "/auth/login" in str(r.url):
            return None
        xsrf = s.cookies.get("XSRF-TOKEN")
        if xsrf:
            return urllib.parse.unquote(xsrf)
    except Exception:
        pass
    return None


def get_info(s, h):
    r = s.get(f"{PANEL_URL}/api/client/servers/{SERVER_ID}", headers=h, timeout=20)
    if not r.ok:
        snippet = r.text[:300].replace("\n", " ")
        if r.status_code == 401:
            raise Exception(f"❌ 获取信息失败 (HTTP 401 未认证，请更新 ORI_COOKIE): {snippet}")
        if r.status_code == 403:
            raise Exception(f"❌ 获取信息失败 (HTTP 403 无权限或被 CF 拦截): {snippet}")
        if r.status_code == 404:
            raise Exception(f"❌ 获取信息失败 (HTTP 404，请检查 SERVER_ID 是否正确): {snippet}")
        raise Exception(f"❌ 获取信息失败 (HTTP {r.status_code}): {snippet}")

    data = r.json()["attributes"]
    server_uuid = data.get("uuid")
    if not server_uuid:
        raise Exception("❌ 未能从接口响应中解析出服务器 UUID")

    renewal = data.get("renewal", 0)
    expires = data.get("expires_at")
    if expires:
        exp = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        days = round((exp - now).total_seconds() / 86400, 1)
    else:
        days = None

    return renewal, days, server_uuid


def check_cooldown(s, h, server_uuid):
    try:
        r = s.get(f"{PANEL_URL}/api/client/servers/{server_uuid}/renew/cooldown", headers=h, timeout=10)
        if r.ok:
            return r.json().get("seconds", 0)
    except Exception:
        pass
    return 999


def visit_ad(s, url, wait):
    try:
        s.get(url, timeout=20)
    except Exception:
        pass

    t = max(MIN_WAIT_SECONDS, wait + random.randint(2, 5))
    print(f"⏳ 停留 {t}s")
    time.sleep(t)


def do_renew(s, h, server_uuid):
    try:
        cd = check_cooldown(s, h, server_uuid)
        if cd > 0:
            print(f"⏳ 冷却中: {cd}s")
            time.sleep(cd)
            return False

        r = s.post(f"{PANEL_URL}/api/client/servers/{server_uuid}/renew/begin", headers=h, timeout=20)
        if not r.ok:
            print(f"❌ begin失败 (HTTP {r.status_code}): {r.text[:200]}")
            return False

        data = r.json()
        ad_url = data.get("url")
        wait = data.get("dwell_seconds", 15)

        if not ad_url:
            print(f"⚠️ 无广告: {data}")
            return False

        print(f"🌐 广告已获取 (dwell={wait}s, keys={list(data.keys())})")
        visit_ad(s, ad_url, wait)

        for _ in range(3):
            r2 = s.get(f"{PANEL_URL}/api/client/renewal/complete", headers=h, timeout=20)
            if r2.status_code in (200, 204):
                print("✅ 成功")
                return True

            snippet = r2.text[:300].replace("\n", " ")
            print(f"⚠️ claim返回 HTTP {r2.status_code}: {snippet}")
            new_xsrf = refresh_xsrf(s)
            if new_xsrf:
                h["X-XSRF-TOKEN"] = new_xsrf

            time.sleep(2)

        print("❌ claim失败")
        return False

    except Exception as e:
        print("❌ 异常:", e)
        return False


def main():
    if not REMEMBER_TOKEN:
        raise Exception("❌ 未设置 ORI_COOKIE")

    singbox_proc = None
    proxies = None

    if HY2_URI:
        try:
            singbox_proc = start_singbox(HY2_URI)
            proxy_url = f"http://{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}"
            proxies = {"http": proxy_url, "https": proxy_url}
            print("🛡️ 代理:", proxy_url)
        except Exception as e:
            stop_singbox(singbox_proc)
            raise Exception(f"❌ HY2 代理启动失败: {e}")
    else:
        print("🌐 直连")

    try:
        print("🕐", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        s, xsrf = make_session(REMEMBER_TOKEN, proxies)
        h = build_headers(xsrf)

        try:
            ip = s.get("https://api.ipify.org?format=json", timeout=10).json()["ip"]
            short_ip = ".".join(ip.split(".")[:2])
            print("🌐 IP:", short_ip)
        except Exception as e:
            print("❌ 获取IP失败:", e)

        renewal, days, server_uuid = get_info(s, h)
        print(f"📅 当前: {renewal} / {days}天 (UUID: {server_uuid[:8]}...)")

        if renewal >= RENEWAL_MAX:
            print("⏭️ 已满")
            return

        count = 0

        while renewal < RENEWAL_MAX:
            ok = do_renew(s, h, server_uuid)
            if not ok:
                break

            count += 1
            time.sleep(random.randint(3, 7))

            renewal, days, server_uuid = get_info(s, h)
            print(f"➡️ {renewal}")

        print(f"🎉 完成 {count} 次")
        send_tg(f"Orihost续期\n次数:{count}\n剩余:{days}天", proxies=proxies)
    finally:
        stop_singbox(singbox_proc)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(e)
        sys.exit(1)
