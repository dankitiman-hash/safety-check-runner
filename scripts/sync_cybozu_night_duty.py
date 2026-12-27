#!/usr/bin/env python3
"""
サイボウズ Office のスケジュールから「サポート電話担当」（および「サポート電話対応」）を
自動取得し、Googleスプレッドシート「運用設定」の「サイボウズ夜間当番」を更新します。

【夜間当番の日付判定ルール（JST）】
- 19:00〜23:59 : 当日の「サポート電話担当」
- 00:00〜08:59 : 前日の「サポート電話担当」（19:00〜翌09:00 の夜勤帯を継続）
- 09:00〜18:59 : 当日夜（19:00〜）の「サポート電話担当」を先行反映

※ 運用設定シートの「テスト期間固定担当者」に名前（例: 担当者名）が入っている間は、
  サイボウズ取得値は参考表示として記録され、実際の未確認通報先は固定担当者が優先されます。

使い方:
  python3 sync_cybozu_night_duty.py --dry-run  # 取得確認のみ
  python3 sync_cybozu_night_duty.py            # GAS API 経由でスプレッドシートへ反映
"""

import argparse
import http.cookiejar
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, date, timezone, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

def get_cybozu_base_url() -> str:
    url = os.environ.get("CYBOZU_BASE_URL", "").strip().rstrip("/")
    if not url:
        raise RuntimeError("環境変数 CYBOZU_BASE_URL が設定されていません。")
    return url


JST = timezone(timedelta(hours=9))


def login_cybozu(base_url: str | None = None) -> urllib.request.OpenerDirector:
    base = (base_url or get_cybozu_base_url()).rstrip("/")
    username = os.environ.get("CYBOZU_USERNAME", "").strip()
    password = os.environ.get("CYBOZU_PASSWORD", "").strip()
    if not username or not password:
        raise RuntimeError("環境変数 CYBOZU_USERNAME / CYBOZU_PASSWORD が設定されていません。")

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", "Mozilla/5.0")]

    html = opener.open(f"{base}/login", timeout=20).read().decode("utf-8", "replace")
    m = re.search(r"cybozu\.data\.REQUEST_TOKEN\s*=\s*'([^']+)'", html)
    if not m:
        raise RuntimeError("サイボウズログイン画面の REQUEST_TOKEN 取得に失敗しました。")

    payload = json.dumps(
        {
            "username": username,
            "password": password,
            "keepUsername": False,
            "redirect": "/o/ag.cgi?page=AGIndex",
            "__REQUEST_TOKEN__": m.group(1),
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{base}/api/auth/login.json?_lc=ja",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{base}/login",
        },
        method="POST",
    )
    res = json.loads(opener.open(req, timeout=20).read().decode("utf-8", "replace"))
    if not res.get("success"):
        raise RuntimeError("サイボウズ Office へのログインに失敗しました。")
    return opener


def clean_person_name(raw_th_text: str) -> str:
    # 「氏名 月予定 電話メモ登録 [履歴]」などから氏名のみを抽出
    cleaned = re.split(r"\s*(?:月予定|電話メモ登録|\[履歴\])", raw_th_text)[0]
    return re.sub(r"\s+", " ", cleaned).strip()


def fetch_night_duty_map(
    opener: urllib.request.OpenerDirector, anchor_date: date, base_url: str | None = None
) -> dict[str, list[str]]:
    base = (base_url or get_cybozu_base_url()).rstrip("/")
    date_param = f"da.{anchor_date.year}.{anchor_date.month}.{anchor_date.day}"
    url = f"{base}/o/ag.cgi?page=ScheduleIndex&GID=0&Date={date_param}"
    html = opener.open(url, timeout=25).read().decode("utf-8", "replace")
    soup = BeautifulSoup(html, "html.parser")

    duty_by_date: dict[str, list[str]] = {}
    for a in soup.find_all("a", href=re.compile(r"page=ScheduleView")):
        title = a.get_text(" ", strip=True)
        if "サポート電話" not in title:
            continue
        href = a.get("href", "")
        dm = re.search(r"Date=da\.(\d+)\.(\d+)\.(\d+)", href)
        if not dm:
            continue
        d_key = f"{int(dm.group(1)):04d}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
        tr = a.find_parent("tr")
        th = tr.find("th") if tr else None
        if not th:
            continue
        person = clean_person_name(th.get_text(" ", strip=True))
        if person:
            duty_by_date.setdefault(d_key, [])
            if person not in duty_by_date[d_key]:
                duty_by_date[d_key].append(person)
    return duty_by_date


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="サイボウズのサポート電話担当を取得してGASへ同期")
    parser.add_argument("--dry-run", action="store_true", help="取得結果の表示のみ（GASへ書き込まない）")
    args = parser.parse_args()

    now_jst = datetime.now(JST)
    # 00:00〜08:59 は前日19:00開始の夜間当番が継続中
    target_date = (now_jst - timedelta(days=1)).date() if now_jst.hour < 9 else now_jst.date()
    target_key = target_date.strftime("%Y-%m-%d")

    opener = login_cybozu()
    duty_map = fetch_night_duty_map(opener, target_date)

    mask_pii = os.environ.get("MASK_PII_LOGS", "").strip().lower() in ("1", "true", "yes")
    print(f"現在時刻(JST): {now_jst.strftime('%Y-%m-%d %H:%M')} / 夜間当番基準日: {target_key} / 取得日数: {len(duty_map)}")
    if not mask_pii:
        print("取得できた今週の「サポート電話担当」一覧:")
        for k in sorted(duty_map.keys()):
            print(f"  {k}: {', '.join(duty_map[k])}")

    names = duty_map.get(target_key, [])
    if not names:
        print(f"警告: {target_key} の「サポート電話担当」が見つかりませんでした。")
        return

    night_duty_name = names[0]
    if mask_pii:
        print(f"=> 本日の夜間当番を取得しました（{len(names)}名）")
    else:
        print(f"=> 本日の夜間当番: {night_duty_name}")

    if args.dry_run:
        return

    gas_url = os.environ.get("GAS_API_URL", "").strip()
    api_token = os.environ.get("API_TOKEN", "").strip()
    if not gas_url or "YOUR_DEPLOYMENT_ID" in gas_url:
        sys.exit("エラー: GAS_API_URL が .env に設定されていません。")

    resp = requests.post(
        gas_url,
        headers={"Content-Type": "text/plain;charset=utf-8"},
        data=json.dumps(
            {"action": "updateNightDuty", "token": api_token, "nightDutyName": night_duty_name},
            ensure_ascii=False,
        ),
        timeout=30,
        allow_redirects=True,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"GAS API エラー: {data.get('error')}")
    if mask_pii:
        print("GAS『運用設定』シートのサイボウズ夜間当番を更新しました。")
    else:
        print(f"GAS『運用設定』シートのサイボウズ夜間当番を更新しました: {night_duty_name}")


if __name__ == "__main__":
    main()
