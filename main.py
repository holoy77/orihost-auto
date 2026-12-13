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
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse

import requests
from seleniumbase import SB

PANEL_URL = "https://panel.orihost.com"
SERVER_ID = "52ae35e7"
RENEWAL_MAX = 21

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
        raise ValueError(f"不支持的协议: {parsed.scheme}")

    server = parsed.hostname
    if not server:
        raise ValueError("HY2 链接缺少服务器地址")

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
    insecure = (get_param("insecure") or get_param("allowInsecure")).lower() in ("1", "true", "yes")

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
        outbound["obfs"] = {"type": obfs_type, "password": obfs_password}

    up_mbps = re.sub(r"\D", "", get_param("upmbps"))
    down_mbps = re.sub(r"\D", "", get_param("downmbps"))
    if up_mbps:
        outbound["up_mbps"] = int(up_mbps)
    if down_mbps:
        outbound["down_mbps"] = int(down_mbps)

    return {
        "log": {"level": "warn"},
        "dns": {"servers": [{"tag": "local-dns", "type": "local"}]},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": LOCAL_PROXY_HOST,
                "listen_port": LOCAL_PROXY_PORT,
            }
        ],
        "outbounds": [outbound],
        "route": {"default_domain_resolver": "local-dns", "final": "proxy"},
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
                print(f"✅ sing-box 已就绪: {LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}")
                return proc
        except OSError:
            time.sleep(0.5)

    proc.terminate()
    raise TimeoutError("sing-box 启动超时")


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


def send_tg(msg: str, proxies=None):
    if not TG_ID or not TG_TOKEN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_ID, "text": msg},
            proxies=proxies,
            timeout=10,
        )
    except Exception:
        pass


def parse_cookies(raw_cookie: str) -> list[dict]:
    cookies = []
    if ";" in raw_cookie or raw_cookie.startswith("remember_web_") or "pterodactyl_session=" in raw_cookie:
        for part in raw_cookie.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                cookies.append({"name": k.strip(), "value": v.strip(), "path": "/"})
    else:
        cookies.append({"name": REMEMBER_COOKIE_NAME, "value": raw_cookie, "path": "/"})
    return cookies


def api_get(sb, path: str) -> dict:
    res = sb.execute_script(
        """
        const xhr = new XMLHttpRequest();
        xhr.open('GET', arguments[0], false);
        xhr.setRequestHeader('Accept', 'application/json');
        xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
        xhr.send(null);
        return {status: xhr.status, text: xhr.responseText};
        """,
        path,
    )
    if res["status"] != 200:
        raise RuntimeError(f"API {path} 返回 HTTP {res['status']}: {res['text'][:200]}")
    return json.loads(res["text"])


def get_server_info(sb) -> tuple[int, str]:
    data = api_get(sb, f"/api/client/servers/{SERVER_ID}")
    attrs = data["attributes"]
    return int(attrs.get("renewal", 0)), attrs["uuid"]


def get_cooldown(sb, server_uuid: str) -> int:
    try:
        data = api_get(sb, f"/api/client/servers/{server_uuid}/renew/cooldown")
        return int(data.get("seconds", 0))
    except Exception:
        return 0


def close_extra_tabs(sb, main_win: str):
    for handle in list(sb.driver.window_handles):
        if handle != main_win:
            try:
                sb.driver.switch_to.window(handle)
                sb.driver.close()
            except Exception:
                pass
    sb.driver.switch_to.window(main_win)


def click_visible_button_by_text(sb, target_text: str) -> bool:
    xpath = (
        "//*[self::button or self::a][contains(translate(normalize-space(.), "
        "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), "
        f"'{target_text.lower()}')]"
    )
    elements = sb.find_elements("xpath", xpath)
    for el in elements:
        try:
            if not el.is_displayed():
                continue
            sb.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
            time.sleep(0.3)
            try:
                el.click()
            except Exception:
                sb.execute_script("arguments[0].click();", el)
            return True
        except Exception:
            continue
    return False


def get_modal_state(sb) -> dict:
    return sb.execute_script(
        """
        const bodyText = (document.body.innerText || '').toLowerCase();
        const hasModal = bodyText.includes('renew your server');
        const thanks = bodyText.includes('thanks for reading');
        const buttons = Array.from(document.querySelectorAll('button')).filter(b => b.offsetParent !== null);
        const readBtn = buttons.find(b => (b.innerText || '').trim().toLowerCase().includes('read article'));
        const claimBtn = buttons.find(b => (b.innerText || '').trim().toLowerCase().includes('claim renewal'));
        const waitBtn = buttons.find(b => /^wait\\b/i.test((b.innerText || '').trim()));
        const hasTurnstile = !!document.querySelector('input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"]');
        const tsInput = document.querySelector('input[name="cf-turnstile-response"]');
        const tsToken = tsInput ? tsInput.value : '';
        return {
            hasModal,
            thanks,
            readFound: !!readBtn,
            hasTurnstile,
            tsPassed: !!(tsToken && tsToken.length > 0),
            waitText: waitBtn ? waitBtn.innerText.trim() : '',
            claimFound: !!claimBtn,
            claimDisabled: claimBtn ? !!(claimBtn.disabled || claimBtn.getAttribute('aria-disabled') === 'true') : true
        };
        """
    )


def get_turnstile_checkbox_coords(sb) -> dict | None:
    return sb.execute_script(
        """
        let el = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
        if (!el) {
            const inp = document.querySelector('input[name="cf-turnstile-response"]');
            if (inp) {
                el = inp.parentElement;
                for (let i = 0; i < 5 && el; i++) {
                    const r = el.getBoundingClientRect();
                    if (r.width >= 200 && r.height >= 50) break;
                    el = el.parentElement;
                }
            }
        }
        if (!el) return null;
        el.scrollIntoView({block: 'center'});
        const r = el.getBoundingClientRect();
        if (r.width < 100 || r.height < 40) return null;
        const borderX = Math.max(0, (window.outerWidth - window.innerWidth) / 2);
        const topChromeY = Math.max(0, window.outerHeight - window.innerHeight);
        const x = Math.round(window.screenX + borderX + r.left + 28);
        const y = Math.round(window.screenY + topChromeY + r.top + r.height / 2);
        return {x, y, left: Math.round(r.left), top: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height)};
        """
    )


def solve_turnstile_in_modal(sb) -> bool:
    print("🛡️ 等待 Cloudflare Turnstile 加载...")
    for sec in range(10):
        st = get_modal_state(sb)
        if st["tsPassed"] or (st["claimFound"] and not st["claimDisabled"]):
            print("✅ Turnstile 自动通过")
            return True
        if st["hasTurnstile"] and sec >= 3:
            break
        time.sleep(1)

    for attempt in range(1, 4):
        coords = get_turnstile_checkbox_coords(sb)
        if coords:
            cx = coords["x"] + (attempt - 1) * 4
            cy = coords["y"]
            print(f"🖱️ 第 {attempt} 次坐标点击 Turnstile ({cx}, {cy}) [box: {coords['w']}x{coords['h']}]")
            try:
                sb.uc_gui_click_x_y(cx, cy)
            except Exception as e:
                print(f"⚠️ uc_gui_click_x_y 异常: {e}")
        else:
            print(f"🖱️ 第 {attempt} 次使用默认方式点击 Turnstile...")
            try:
                sb.uc_gui_click_captcha()
            except Exception as e:
                print(f"⚠️ uc_gui_click_captcha 异常: {e}")

        for _ in range(10):
            st = get_modal_state(sb)
            if st["tsPassed"] or (st["claimFound"] and not st["claimDisabled"]):
                print("✅ Turnstile 验证通过")
                return True
            time.sleep(1)

    print("⚠️ Turnstile 多次点击后仍未通过")
    return False


def do_browser_renew(sb, server_uuid: str, before_renewal: int) -> tuple[bool, int]:
    cd = get_cooldown(sb, server_uuid)
    if cd > 0:
        print(f"⏳ 冷却中，等待 {cd + 2}s...")
        time.sleep(cd + 2)

    main_win = sb.driver.current_window_handle

    modal_opened = False
    for attempt in range(1, 4):
        if click_visible_button_by_text(sb, "renew server"):
            print(f"🖱️ 已点击 Renew server (第 {attempt} 次)")
            time.sleep(2)
            if get_modal_state(sb)["hasModal"]:
                modal_opened = True
                break
        time.sleep(1.5)

    if not modal_opened:
        sb.save_screenshot("debug_no_modal.png")
        print("❌ 未检测到 Renew your server 弹窗")
        close_extra_tabs(sb, main_win)
        return False, before_renewal

    if get_modal_state(sb)["readFound"]:
        if click_visible_button_by_text(sb, "read article"):
            print("🖱️ 已点击 Read article，等待广告标签页打开...")
            time.sleep(3)
            if len(sb.driver.window_handles) > 1:
                sb.driver.switch_to.window(main_win)
                print("📑 广告标签页已打开（保持后台打开），切回主页面等待倒计时")
        else:
            sb.save_screenshot("debug_read_fail.png")
            print("❌ 点击 Read article 失败")
            close_extra_tabs(sb, main_win)
            return False, before_renewal

    countdown_done = False
    for sec in range(45):
        st = get_modal_state(sb)
        if st["thanks"] or st["claimFound"] or st["hasTurnstile"]:
            print(f"✅ 广告倒计时结束 (耗时 {sec}s)")
            countdown_done = True
            break
        if sec % 5 == 0:
            print(f"⏳ 等待倒计时: {st['waitText'] or '倒计时中...'}")
        time.sleep(1)

    if not countdown_done:
        sb.save_screenshot("debug_countdown_timeout.png")
        print("❌ 广告倒计时超时")
        close_extra_tabs(sb, main_win)
        return False, before_renewal

    solve_turnstile_in_modal(sb)
    time.sleep(1)

    claimed = False
    for _ in range(10):
        st = get_modal_state(sb)
        if st["claimFound"] and not st["claimDisabled"]:
            if click_visible_button_by_text(sb, "claim renewal"):
                print("🖱️ 已点击 Claim renewal")
                claimed = True
                break
        time.sleep(1)

    if not claimed:
        sb.save_screenshot("debug_claim_disabled.png")
        print("❌ 未能点击 Claim renewal 按钮（Turnstile 未通过）")
        close_extra_tabs(sb, main_win)
        return False, before_renewal

    time.sleep(5)
    close_extra_tabs(sb, main_win)

    after_renewal, _ = get_server_info(sb)
    if after_renewal > before_renewal:
        print(f"✅ 续期成功: {before_renewal} -> {after_renewal} 天")
        return True, after_renewal

    sb.save_screenshot("debug_after_claim.png")
    print(f"⚠️ 点击后天数未增加 (仍为 {after_renewal} 天)")
    return False, after_renewal


def main():
    if not REMEMBER_TOKEN:
        raise RuntimeError("❌ 未设置 ORI_COOKIE")

    singbox_proc = None
    proxies = None
    sb_proxy = None

    if HY2_URI:
        singbox_proc = start_singbox(HY2_URI)
        sb_proxy = f"{LOCAL_PROXY_HOST}:{LOCAL_PROXY_PORT}"
        proxy_url = f"http://{sb_proxy}"
        proxies = {"http": proxy_url, "https": proxy_url}
        print("🛡️ 代理:", proxy_url)
    else:
        print("🌐 直连")

    try:
        print("🕐", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        try:
            ip = requests.get("https://api.ipify.org?format=json", proxies=proxies, timeout=10).json()["ip"]
            print("🌐 IP:", ".".join(ip.split(".")[:2]))
        except Exception as e:
            print("⚠️ 获取IP失败:", e)

        with SB(uc=True, xvfb=True, proxy=sb_proxy) as sb:
            sb.set_window_position(0, 0)
            sb.set_window_size(1280, 900)

            sb.uc_open_with_reconnect(f"{PANEL_URL}/auth/login", 4)
            time.sleep(2)

            for c in parse_cookies(REMEMBER_TOKEN):
                sb.driver.add_cookie(c)

            target_url = f"{PANEL_URL}/server/{SERVER_ID}"
            sb.uc_open_with_reconnect(target_url, 4)
            time.sleep(4)

            if "/auth/login" in sb.get_current_url():
                sb.save_screenshot("debug_login.png")
                raise RuntimeError("❌ ORI_COOKIE 已失效，被重定向至登录页")

            renewal, server_uuid = get_server_info(sb)
            print(f"📅 当前剩余: {renewal} 天 (UUID: {server_uuid[:8]}...)")

            if renewal >= RENEWAL_MAX:
                print("⏭️ 已满，无需续期")
                return

            count = 0
            while renewal < RENEWAL_MAX:
                ok, renewal = do_browser_renew(sb, server_uuid, renewal)
                if not ok:
                    break
                count += 1
                time.sleep(random.randint(3, 6))
                sb.refresh()
                time.sleep(3)

            print(f"🎉 完成 {count} 次，当前剩余 {renewal} 天")
            send_tg(f"Orihost续期完成\n本次次数: {count}\n当前剩余: {renewal} 天", proxies=proxies)

    except Exception as e:
        send_tg(f"Orihost续期失败\n原因: {e}", proxies=proxies)
        raise
    finally:
        stop_singbox(singbox_proc)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(e)
        sys.exit(1)
