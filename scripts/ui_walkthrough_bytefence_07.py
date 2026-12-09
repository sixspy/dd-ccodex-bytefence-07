#!/usr/bin/env python3
"""bytefence-07 真实浏览器走查：登录 → 切口7复现 → 五个收工页面截图 + 控制台错误收集。

需要 Playwright Chromium（本机已用 LD_LIBRARY_PATH 补 libatomic）。
用法：
    LD_LIBRARY_PATH=/tmp/pw-libs/root/usr/lib/x86_64-linux-gnu \
    /tmp/bytefence-venv/bin/python scripts/ui_walkthrough_bytefence_07.py \
        --base-url http://127.0.0.1:14711 --out /tmp/bytefence-ui-shots
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:14711")
    ap.add_argument("--out", default="/tmp/bytefence-ui-shots")
    ap.add_argument("--stress", action="store_true", help="在重叠台再点一次并发压测按钮")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    console_errors: list[str] = []
    page_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
        )
        page = browser.new_page(viewport={"width": 1500, "height": 1100})
        page.on("console", lambda msg: console_errors.append(f"{msg.type}: {msg.text}") if msg.type == "error" else None)
        page.on("pageerror", lambda exc: page_errors.append(f"pageerror: {exc}"))

        page.goto(args.base_url + "/", wait_until="networkidle", timeout=30000)
        page.wait_for_selector(".login-stage", timeout=15000)
        page.screenshot(path=str(out / "01-login.png"), full_page=True)

        # 真实登录表单
        page.fill(".login-stage input[type=text], .login-stage input:not([type=password])", "fence01")
        page.fill(".login-stage input[type=password]", "fence01")
        page.click(".login-stage button.wide")
        page.wait_for_selector(".workspace", timeout=20000)
        page.wait_for_selector(".overlap-desk", timeout=20000)
        time.sleep(1.5)  # 等 scenario/board 首载
        page.screenshot(path=str(out / "02-ingest-overlap-initial.png"), full_page=True)

        # 点击底部切口坞的第 7 刀按钮（标题含区间重叠）
        cut7 = page.locator(".cut-dock button", has_text="区间重叠声明禁双写正式区")
        cut7.wait_for(timeout=10000)
        cut7.click()
        # 等两张裁决卡出现且看板出现 SMP-OVERLAP-07 行
        page.wait_for_selector(".ovl-verdict.is-ok", timeout=30000)
        page.wait_for_function(
            "() => document.querySelector('.ovl-table') && document.body.innerText.includes('SMP-OVERLAP-07-A')",
            timeout=20000,
        )
        time.sleep(1.0)
        page.screenshot(path=str(out / "03-overlap-scenario-result.png"), full_page=True)

        # 可选：UI 触发并发压测
        if args.stress:
            page.click(".ovl-stress button")
            page.wait_for_selector(".ovl-stress-report.is-ok", timeout=120000)
            time.sleep(0.5)
            page.screenshot(path=str(out / "04-overlap-stress.png"), full_page=True)

        # 解码预览页：载入 SMP-OVERLAP-07 样本（目录点击会把紧凑 A hex 填入正文），刷新预览
        page.click("nav.tabs button:has-text('解码预览')")
        time.sleep(0.5)
        page.click("nav.tabs button:has-text('样本投喂台')")
        page.locator(".sample-list button.linkish", has_text="SMP-OVERLAP-07").first.click()
        time.sleep(0.3)
        page.click("nav.tabs button:has-text('解码预览')")
        page.click(".preview-actions button:has-text('刷新预览')")
        page.wait_for_selector(".tree-list", timeout=15000)
        page.wait_for_function("() => document.body.innerText.includes('区间声明')", timeout=10000)
        time.sleep(0.5)
        page.screenshot(path=str(out / "05-decode-preview.png"), full_page=True)

        # 正式记录册
        page.click("nav.tabs button:has-text('正式记录册')")
        page.wait_for_function("() => document.body.innerText.includes('SMP-OVERLAP-07-A')", timeout=10000)
        time.sleep(0.5)
        page.screenshot(path=str(out / "06-official-registry.png"), full_page=True)

        # 隔离草稿台（按面板标题定位，避免命中其他页的 registry-table）
        page.click("nav.tabs button:has-text('隔离草稿台')")
        isolate_panel = page.locator("section.desk-panel", has=page.locator("h2", has_text="隔离草稿台")).last
        isolate_panel.locator(".registry-table").wait_for(state="visible", timeout=10000)
        page.wait_for_function(
            "() => [...document.querySelectorAll('h2')].some(h => h.textContent.includes('隔离草稿台'))",
            timeout=5000,
        )
        time.sleep(0.5)
        page.screenshot(path=str(out / "07-isolate-desk.png"), full_page=True)

        # 内存与稳定看板
        page.click("nav.tabs button:has-text('内存与稳定看板')")
        stability_panel = page.locator("section.desk-panel", has=page.locator("h2", has_text="内存与稳定看板")).last
        stability_panel.locator(".kit-card").wait_for(state="visible", timeout=10000)
        page.wait_for_function("() => document.body.innerText.includes('区间重叠防护')", timeout=10000)
        time.sleep(1.0)
        page.screenshot(path=str(out / "08-stability-board.png"), full_page=True)

        # 回到投喂台截最终重叠面（含最新计数）
        page.click("nav.tabs button:has-text('样本投喂台')")
        time.sleep(0.8)
        page.screenshot(path=str(out / "09-ingest-final.png"), full_page=True)

        browser.close()

    report = {
        "screenshots": sorted(str(p) for p in out.glob("*.png")),
        "console_errors": [e for e in console_errors if "favicon" not in e],
        "page_errors": page_errors,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    bad = report["console_errors"] + report["page_errors"]
    if bad:
        print("UI_WALKTHROUGH: FAIL (browser errors)", file=sys.stderr)
        return 1
    print("UI_WALKTHROUGH: PASS (all five pages rendered, cut-7 flow executed, no browser errors)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
