#!/usr/bin/env python3
"""
珩远自动登录脚本 - Playwright 版本（适合服务器 headless 环境）
使用 Playwright + 图鉴打码 自动完成滑块验证并获取 Cookie
"""

import time
import os
import sys
import base64
import json
import random
import math
from playwright.sync_api import sync_playwright
from PIL import Image
from io import BytesIO
import requests


def bezier_curve(start, end, control_points=2, steps=100):
    """生成贝塞尔曲线轨迹点（模拟真实人类拖动）"""
    points = [start]

    # 生成控制点（在起点和终点之间随机偏移）
    controls = []
    for i in range(control_points):
        t = (i + 1) / (control_points + 1)
        x = start[0] + (end[0] - start[0]) * t + random.randint(-20, 20)
        y = start[1] + random.randint(-10, 10)
        controls.append((x, y))

    # 构建完整控制点序列
    all_points = [start] + controls + [end]

    # 生成贝塞尔曲线上的点
    for i in range(1, steps):
        t = i / steps
        point = bezier_point(all_points, t)
        points.append(point)

    points.append(end)
    return points


def bezier_point(points, t):
    """计算贝塞尔曲线上 t 位置的点"""
    if len(points) == 1:
        return points[0]

    new_points = []
    for i in range(len(points) - 1):
        x = (1 - t) * points[i][0] + t * points[i + 1][0]
        y = (1 - t) * points[i][1] + t * points[i + 1][1]
        new_points.append((x, y))

    return bezier_point(new_points, t)


def human_like_drag(page, start_x, start_y, distance):
    """使用贝塞尔曲线模拟真实人类拖动"""
    end_x = start_x + distance
    end_y = start_y + random.randint(-3, 3)

    # 生成轨迹点（100-150个点，模拟人类拖动的细腻程度）
    steps = random.randint(100, 150)
    trajectory = bezier_curve((start_x, start_y), (end_x, end_y),
                             control_points=2, steps=steps)

    # 鼠标移动到起点
    page.mouse.move(start_x, start_y)
    time.sleep(random.uniform(0.15, 0.25))

    # 按下
    page.mouse.down()
    time.sleep(random.uniform(0.05, 0.1))

    # 沿轨迹拖动（变速：快→慢→停顿→快→慢）
    for i, (x, y) in enumerate(trajectory[1:], 1):
        progress = i / len(trajectory)

        # 速度曲线：开始快、中间慢、结尾快
        if progress < 0.7:
            delay = random.uniform(0.001, 0.005)  # 快速
        elif progress < 0.85:
            delay = random.uniform(0.008, 0.015)  # 减速
        elif progress < 0.92:
            delay = random.uniform(0.02, 0.04)    # 进一步减速
        else:
            delay = random.uniform(0.01, 0.02)    # 最后冲刺

        page.mouse.move(x, y)
        time.sleep(delay)

    # 到达目标后短暂停顿（人类确认对齐的动作）
    time.sleep(random.uniform(0.15, 0.25))

    # 松开
    page.mouse.up()
    time.sleep(random.uniform(0.08, 0.12))


def ttshitu_recognize_slider(bg_image, slider_image, username, password):
    """调用图鉴打码 API 识别滑块缺口位置

    文档：http://www.ttshitu.com/docs/slide.html
    题型ID：33（滑块验证码）
    """

    # 图片转 base64
    bg_buffer = BytesIO()
    bg_image.save(bg_buffer, format='PNG')
    bg_base64 = base64.b64encode(bg_buffer.getvalue()).decode('utf-8')

    slider_buffer = BytesIO()
    slider_image.save(slider_buffer, format='PNG')
    slider_base64 = base64.b64encode(slider_buffer.getvalue()).decode('utf-8')

    # 图鉴 API 地址
    url = "http://api.ttshitu.com/predict"

    # 请求参数
    data = {
        "username": username,
        "password": password,
        "typeid": 33,  # 滑块验证码
        "image": bg_base64,
        "imgtwo": slider_base64  # 滑块小图
    }

    try:
        response = requests.post(url, json=data, timeout=20)
        result = response.json()

        print(f"  图鉴 API 返回: {result}")

        if result.get('success'):
            # 图鉴返回格式：{"success": true, "data": {"result": "123,45"}}
            # result 是 "x,y" 格式，我们只需要 x 坐标
            result_str = result['data']['result']
            gap_x = int(result_str.split(',')[0])
            print(f"  图鉴识别到缺口位置: {gap_x}px")
            return gap_x
        else:
            err_msg = result.get('message', '未知错误')
            print(f"  图鉴识别失败: {err_msg}")

    except Exception as e:
        print(f"  图鉴 API 调用异常: {e}")

    # 兜底：返回图片中间偏右位置
    fallback = int(bg_image.width * 0.6)
    print(f"  使用兜底位置: {fallback}px")
    return fallback


def auto_login_hengyuan(username, password, headless=False):
    """
    自动登录珩远系统并返回 Cookie

    Args:
        username: 用户名
        password: 密码
        headless: 是否无头模式（默认 False，台式机用非 headless 避免被检测）

    Returns:
        完整的 Cookie 字符串
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        # 登录页 innerWidth < 1350 会弹"屏幕尺寸过小"遮罩挡住滑块，固定大视口
        context = browser.new_context(viewport={'width': 1920, 'height': 1080})
        page = context.new_page()
        # 滑块实例是 layui 闭包变量，hook SliderCaptcha.init 把它挂到 window.__SI
        page.add_init_script("""
        (function(){ var _v;
          Object.defineProperty(window, 'SliderCaptcha', {
            configurable: true, get: function(){ return _v; },
            set: function(v){ _v = v; if (v && v.init) { var orig = v.init;
              v.init = function(opts){ var inst = orig.call(v, opts); window.__SI = inst; return inst; }; } }
          });
        })();
        """)

        try:
            print("正在打开珩远登录页...")
            page.goto('https://szhygj.t6soft.com/clogon', wait_until='networkidle')

            # 填写用户名密码
            print("填写登录信息...")
            page.fill('input[name="userid"]', username)
            page.fill('input[name="password"]', password)

            time.sleep(2)

            # 等待滑块加载
            print("检测滑块验证...")
            page.wait_for_selector('.slider-captcha-btn', timeout=15000)
            print("找到滑块，开始自动识别...")

            # 图鉴账号单独命名，避免覆盖函数入参 username/password
            tts_user = os.getenv('TTSHITU_USERNAME')
            tts_pass = os.getenv('TTSHITU_PASSWORD')
            if not tts_user or not tts_pass:
                raise Exception("缺少图鉴账号配置：TTSHITU_USERNAME / TTSHITU_PASSWORD")

            time.sleep(1)
            # 滑块是按比例移动的：pieceLeft=(dx/maxMove)*pieceMax，
            # 拖动距离要按 maxMove/pieceMax 反解，不能直接用缺口像素差
            dims = page.evaluate("""() => {
                const bg = document.querySelector('.slider-captcha-bg'),
                      piece = document.querySelector('.slider-captcha-piece'),
                      btn = document.querySelector('.slider-captcha-btn'),
                      track = document.querySelector('.slider-captcha-track');
                return {maxMove: track.clientWidth - btn.offsetWidth,
                        pieceMax: bg.clientWidth - piece.offsetWidth,
                        dpr: window.devicePixelRatio};
            }""")
            print(f"滑块尺寸: {dims}")

            bg_element = page.locator('.slider-captcha-bg')
            slider_piece = page.locator('.slider-captcha-piece')
            slider_btn = page.locator('.slider-captcha-btn')

            # 自适应重试：围绕理论位置微调补偿值
            retry_offsets = [0, -3, 3, -6, 6, -10, 10]
            passed = False

            for attempt, offset in enumerate(retry_offsets, 1):
                bg_box = bg_element.bounding_box()
                btn_box = slider_btn.bounding_box()
                if not bg_box or not btn_box:
                    raise Exception("无法获取滑块位置")

                # 每次重试都重新识别（失败后组件可能已换图）
                gap_in_image = ttshitu_recognize_slider(
                    Image.open(BytesIO(bg_element.screenshot())),
                    Image.open(BytesIO(slider_piece.screenshot())),
                    tts_user, tts_pass)
                gap_css = gap_in_image / dims['dpr']
                drag_distance = gap_css * dims['maxMove'] / dims['pieceMax'] + offset

                print(f"\n[尝试 {attempt}/{len(retry_offsets)}]")
                print(f"  图鉴缺口={gap_in_image}px css={gap_css:.0f}px 补偿={offset:+d}px")
                print(f"  → 拖动距离={drag_distance:.1f}px")

                start_x = btn_box['x'] + btn_box['width'] / 2
                start_y = btn_box['y'] + btn_box['height'] / 2
                human_like_drag(page, start_x, start_y, drag_distance)

                print("  滑块拖动完成，等待验证结果...")
                time.sleep(2)

                # 成功的唯一标志是组件加上 is-pass class（遮罩层数量不可靠）
                cls = page.evaluate("document.getElementById('sliderCaptcha').className")
                if 'is-pass' in cls:
                    print(f"✓ 滑块验证通过（补偿值={offset:+d}px 有效）")
                    passed = True
                    break

                tip = page.locator('.slider-captcha-tip')
                tip_text = tip.text_content() if tip.count() > 0 else ''
                print(f"  ✗ 验证失败: {tip_text!r}，等待验证码刷新...")
                if attempt < len(retry_offsets):
                    time.sleep(2)

            if not passed:
                raise Exception(f"滑块验证失败（图鉴识别={gap_in_image}px，尝试了 {retry_offsets}）")

            # layui 登录按钮在无头环境不触发提交（form 事件没绑定），
            # 直接 POST /logon/checkLogon，等价于页面自己的 logon()
            print("提交登录...")
            resp_text = page.evaluate("""async (c) => {
                const body = new URLSearchParams({usertype: 'client', userid: c.u, password: c.p,
                    logontype: 'userAccount', pcinfo: JSON.stringify({os: 'Mac'}),
                    captchaToken: window.__SI.getToken()});
                const r = await fetch('/logon/checkLogon', {method: 'POST',
                    headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                              'X-Requested-With': 'XMLHttpRequest'},
                    body});
                return await r.text();
            }""", {'u': username, 'p': password})
            print(f"登录响应: {resp_text[:200]}")
            try:
                resp_json = json.loads(resp_text)
            except Exception:
                resp_json = {}
            if resp_json.get('code') != 0:
                raise Exception(f"登录失败: {resp_text[:300]}")

            try:
                page.goto('https://szhygj.t6soft.com/admin/main', wait_until='networkidle', timeout=20000)
            except Exception:
                pass

            # 提取所有 Cookie，JSESSIONID 必须排第一位（珩远服务端可能有顺序要求）
            cookies = context.cookies()
            jsessionid = next((c for c in cookies if c['name'] == 'JSESSIONID'), None)
            if not jsessionid:
                raise Exception(f"未获取到 JSESSIONID（cookies: {[c['name'] for c in cookies]}）")
            other_cookies = [c for c in cookies if c['name'] != 'JSESSIONID']

            cookie_str = f"JSESSIONID={jsessionid['value']}"
            if other_cookies:
                cookie_str += "; " + "; ".join([f"{c['name']}={c['value']}" for c in other_cookies])

            print(f"Cookie 提取成功")
            return cookie_str

        finally:
            browser.close()


def update_env_file(cookie_str):
    """更新 .env 文件中的 HENGYUAN_TOKEN"""
    # 优先本地 .env（台式机），回退服务器路径
    env_path = '.env' if os.path.exists('.env') else '/opt/logistics-sync-db/shared/.env'

    with open(env_path, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    updated = False
    for i, line in enumerate(lines):
        if line.startswith('HENGYUAN_TOKEN='):
            lines[i] = f'HENGYUAN_TOKEN={cookie_str}\n'
            updated = True
            break

    if updated:
        with open(env_path, 'w', encoding='utf-8') as f:
            f.writelines(lines)
        print(f"✓ 已更新 {env_path} 中的 HENGYUAN_TOKEN")
    else:
        print("⚠ 未找到 HENGYUAN_TOKEN 配置项")


if __name__ == '__main__':
    from dotenv import load_dotenv

    # 优先本地 .env，回退服务器路径
    env_path = '.env' if os.path.exists('.env') else '/opt/logistics-sync-db/shared/.env'
    load_dotenv(env_path)

    username = os.getenv('HENGYUAN_USERNAME')
    password = os.getenv('HENGYUAN_PASSWORD')

    if not username or not password:
        print("错误: 请先在 .env 中配置 HENGYUAN_USERNAME 和 HENGYUAN_PASSWORD")
        sys.exit(1)

    try:
        # 台式机默认非 headless（可见浏览器），服务器传 --headless 参数
        import sys
        headless = '--headless' in sys.argv

        cookie = auto_login_hengyuan(username, password, headless=headless)
        update_env_file(cookie)
        print("\n✓ 珩远自动登录完成，Cookie 已更新到 .env")

    except Exception as e:
        print(f"\n✗ 自动登录失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
