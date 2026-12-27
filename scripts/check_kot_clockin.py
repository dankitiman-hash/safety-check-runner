#!/usr/bin/env python3
"""
Oplus 当日シフト × KING OF TIME 出勤打刻照合 → 勤務開始時刻時点「未出勤アラート」自動通知スクリプト
（ハイブリッド方式：通常時は KING OF TIME 公式 WebAPI、利用禁止時間帯 08:30-10:00 / 17:30-18:30 JST および API障害時は KOT管理画面へ自動フォールバック）

機能:
  1. Oplus 対象各店舗から現在時刻（JST）に開始済みのシフト（開始から 0〜60分以内）を抽出
  2. KING OF TIME の当日出勤打刻を取得
     - 通常時間帯 & KOT_API_TOKEN 設定時: 公式 WebAPI (https://api.kingtime.jp/v1.0)
     - 禁止時間帯 (08:30-10:00 / 17:30-18:30 JST) または WebAPI 認証/一時エラー時:
       KOT 管理画面 (/working/daily_working_list) へ自動フォールバック
  3. 勤務開始時刻を過ぎているのに KOT 出勤打刻が確認できないスタッフを検知
  4. GAS API (getEscalationPlan) から現在の担当管理者（テスト期間中は24時間固定担当者、
     本番は 19:00-09:00 サイボウズ夜間当番 / 09:00-19:00 昼間担当者）の Push購読情報を取得し、
     管理者PWAへ「⚠️【未出勤】〇〇さん（店舗名）」を即時通知（同一シフト1回のみ重複抑止）

使い方:
  python3 check_kot_clockin.py --dry-run   # 通知せず照合結果のみ表示
  python3 check_kot_clockin.py             # 本番実行
"""

import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from pywebpush import WebPushException

from run_escalation_push import call_gas, resolve_vapid_key_path, send_push
from sync_cybozu_night_duty import get_cybozu_base_url
from sync_oplus_to_sheet import (
    extract_active_shift_window,
    fetch_branch_slots,
    fetch_branch_users,
    get_oplus_session,
    normalize_emp_id,
    normalize_name,
)

JST = timezone(timedelta(hours=9))
KOT_API_BASE = "https://api.kingtime.jp/v1.0"
KOT_ADMIN_URL = "https://s2.ta.kingoftime.jp/admin"


def is_kot_webapi_prohibited_window(now_jst: datetime) -> bool:
    """KING OF TIME 公式 WebAPI の利用禁止時間帯（JST 08:30-10:00 / 17:30-18:30）を判定する。"""
    hm = now_jst.hour * 60 + now_jst.minute
    # 安全マージン込み: 08:29-10:01 / 17:29-18:31
    return (8 * 60 + 29 <= hm <= 10 * 60 + 1) or (17 * 60 + 29 <= hm <= 18 * 60 + 31)


def extract_code_tail4(raw_code: str) -> str:
    """KOT 従業員コード（例: xxxx1234 / 1234）から末尾4桁を抽出する。"""
    s = unicodedata.normalize("NFKC", str(raw_code or "")).strip()
    m = re.search(r"(\d{4})$", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"\d{1,4}", s):
        return s.zfill(4)
    return ""


def fetch_kot_punches_webapi(api_token: str, target_date: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """
    KING OF TIME 公式 WebAPI から指定日 (YYYY-MM-DD) の出勤打刻一覧を取得する。
    戻り値: (punches_by_code4, punches_by_norm_name)  値は HH:MM または ISO文字列リスト
    """
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json; charset=utf-8",
    }

    # 1. 従業員マスタ（employeeKey -> code4, norm_name）
    r_emp = requests.get(f"{KOT_API_BASE}/employees", headers=headers, timeout=25)
    if r_emp.status_code != 200:
        raise RuntimeError(f"KOT WebAPI /employees HTTP {r_emp.status_code}")
    emp_map: dict[str, tuple[str, str]] = {}
    for emp in r_emp.json() or []:
        ekey = str(emp.get("key") or emp.get("employeeKey") or "").strip()
        code4 = extract_code_tail4(emp.get("code", ""))
        full_name = normalize_name(f"{emp.get('lastName', '')}{emp.get('firstName', '')}")
        if ekey:
            emp_map[ekey] = (code4, full_name)

    # 2. 日別打刻データ（/daily-workings/timerecord/{date} がリアルタイム打刻に最適）
    r_tr = requests.get(
        f"{KOT_API_BASE}/daily-workings/timerecord/{target_date}",
        headers=headers,
        timeout=25,
    )
    if r_tr.status_code != 200:
        raise RuntimeError(f"KOT WebAPI /daily-workings/timerecord HTTP {r_tr.status_code}")

    by_code: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}

    for day_block in r_tr.json() or []:
        for dw in day_block.get("dailyWorkings") or []:
            ekey = str(dw.get("employeeKey") or "").strip()
            code4, norm_name = emp_map.get(ekey, ("", ""))
            records = dw.get("timeRecord") or []
            clock_ins: list[str] = []
            for rec in records:
                # code == "1" または name に "出勤" を含む打刻を出勤打刻として扱う
                rec_code = str(rec.get("code", "")).strip()
                rec_name = str(rec.get("name", "")).strip()
                rec_time = str(rec.get("time", "")).strip()
                if rec_time and (rec_code == "1" or "出勤" in rec_name):
                    clock_ins.append(rec_time)
            if clock_ins:
                if code4:
                    by_code.setdefault(code4, []).extend(clock_ins)
                if norm_name:
                    by_name.setdefault(norm_name, []).extend(clock_ins)

    return by_code, by_name


def fetch_kot_punches_admin(
    login_id: str,
    password: str,
    target_date: str,
    section_ids: list[str] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """
    KING OF TIME 管理画面 (/working/daily_working_list) から指定日 (YYYY-MM-DD) の出勤打刻を取得する。
    WebAPI利用禁止時間帯（08:30-10:00 / 17:30-18:30 JST）や API障害時の自動フォールバック用。
    """
    y, m, d = target_date.split("-")
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})

    r0 = sess.get(KOT_ADMIN_URL, timeout=20)
    r0.raise_for_status()
    soup0 = BeautifulSoup(r0.text, "html.parser")
    form = soup0.find("form")
    if not form:
        raise RuntimeError("KOT管理画面ログインフォーム取得失敗")
    action = form.get("action") or KOT_ADMIN_URL
    if action.startswith("/"):
        action = "https://s2.ta.kingoftime.jp" + action
    login_data = {
        inp.get("name"): inp.get("value", "")
        for inp in form.find_all("input")
        if inp.get("name")
    }
    login_data["login_id"] = login_id
    login_data["login_password"] = password

    r1 = sess.post(action, data=login_data, timeout=25, allow_redirects=True)
    r1.raise_for_status()
    soup1 = BeautifulSoup(r1.text, "html.parser")
    a_daily = soup1.find("a", href=re.compile(r"page_id=/working/daily_working_list"))
    if not a_daily:
        raise RuntimeError("KOT管理画面ログイン失敗（日別データリンク未検出）")

    daily_href = a_daily["href"]
    daily_url = "https://s2.ta.kingoftime.jp" + daily_href if daily_href.startswith("/") else daily_href
    r2 = sess.get(daily_url, timeout=25)
    r2.raise_for_status()
    soup2 = BeautifulSoup(r2.text, "html.parser")
    f2 = soup2.find("form")
    if not f2:
        raise RuntimeError("KOT日別データフォーム取得失敗")
    act2 = f2.get("action") or daily_url
    if act2.startswith("/"):
        act2 = "https://s2.ta.kingoftime.jp" + act2

    base_post = {
        inp.get("name"): inp.get("value", "")
        for inp in f2.find_all("input")
        if inp.get("name") and inp.get("type") == "hidden"
    }
    base_post["year"] = str(int(y))
    base_post["month"] = str(int(m))
    base_post["day"] = str(int(d))
    base_post["working_type_item_0"] = "1"
    base_post["display_limit"] = "100"
    base_post["page_id"] = "/working/daily_working_list"

    if section_ids:
        base_post["section_item_0"] = "0"
        for sid in section_ids:
            base_post[f"section_item_{sid}"] = "1"
    else:
        base_post["section_item_0"] = "1"

    by_code: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}

    # 100件超の場合もページ送り取得（最大5ページ＝500名）
    for page_idx in range(5):
        post_data = dict(base_post)
        if page_idx > 0:
            post_data["display_offset"] = str(page_idx * 100)
        r3 = sess.post(act2, data=post_data, timeout=25)
        r3.raise_for_status()
        soup3 = BeautifulSoup(r3.text, "html.parser")

        page_rows = 0
        for tr in soup3.select("table tbody tr"):
            tds = tr.find_all("td")
            if len(tds) < 11:
                continue
            no = tds[0].get_text(strip=True)
            if not no.isdigit():
                continue
            page_rows += 1
            col_name_raw = tds[3].get_text(" ", strip=True)
            col_in_raw = tds[9].get_text(" ", strip=True)
            times = re.findall(r"\b\d{1,2}:\d{2}\b", col_in_raw)
            if not times:
                continue
            m_code = re.search(r"(\d{4})", col_name_raw)
            code4 = m_code.group(1) if m_code else ""
            # 名前セルから先頭の従業員コード部分を除去して正規化
            name_only = re.sub(r"^[A-Za-z0-9_-]+\s*", "", col_name_raw)
            norm_name = normalize_name(name_only)
            if code4:
                by_code.setdefault(code4, []).extend(times)
            if norm_name:
                by_name.setdefault(norm_name, []).extend(times)

        if page_rows < 100:
            break

    return by_code, by_name


def fetch_kot_punches_hybrid(
    target_date: str,
    now_jst: datetime,
    mask_pii: bool,
) -> tuple[str, dict[str, list[str]], dict[str, list[str]]]:
    """
    KING OF TIME 出勤打刻取得:
      - デフォルトは KOT 管理画面方式（IP制限なし・8:30-10:00/17:30-18:30の禁止時間帯なし・24時間対応）
      - 固定IP環境で公式 WebAPI を併用したい場合のみ KOT_USE_WEBAPI=1 で有効化可能
    戻り値: (mode_used, by_code, by_name)
    """
    use_webapi = os.environ.get("KOT_USE_WEBAPI", "").strip().lower() in ("1", "true", "yes")
    api_token = os.environ.get("KOT_API_TOKEN", "").strip()
    kot_login_id = os.environ.get("KOT_LOGIN_ID", "").strip()
    kot_password = os.environ.get("KOT_PASSWORD", "").strip()
    sec_raw = os.environ.get("KOT_SECTION_IDS", "").strip()
    section_ids = [x.strip() for x in sec_raw.split(",") if x.strip()] if sec_raw else None

    if use_webapi and api_token and not is_kot_webapi_prohibited_window(now_jst):
        try:
            by_code, by_name = fetch_kot_punches_webapi(api_token, target_date)
            return ("webapi", by_code, by_name)
        except Exception as exc:
            print(f"[INFO] KOT WebAPI取得スキップ ({type(exc).__name__}) -> 管理画面へ切替")

    if not kot_login_id or not kot_password:
        raise RuntimeError("KOT管理画面用の KOT_LOGIN_ID / KOT_PASSWORD が未設定です。")

    by_code, by_name = fetch_kot_punches_admin(kot_login_id, kot_password, target_date, section_ids)
    return ("admin", by_code, by_name)


def load_state(state_path: Path) -> dict[str, str]:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state_path: Path, state: dict[str, str], now_jst: datetime) -> None:
    # 3日以上前のキーを自動掃除
    cutoff = (now_jst - timedelta(days=3)).isoformat()
    cleaned = {k: v for k, v in state.items() if str(v) >= cutoff}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="Oplusシフト × KOT打刻 勤務開始時点の未出勤アラート")
    parser.add_argument("--dry-run", action="store_true", help="通知せず照合結果のみ表示")
    parser.add_argument(
        "--grace-minutes",
        type=int,
        default=int(os.environ.get("KOT_NOSHOW_GRACE_MINUTES", "0")),
        help="開始時刻からの猶予分数（デフォルト: 0＝勤務開始時刻時点で即時確認）",
    )
    parser.add_argument(
        "--window-minutes",
        type=int,
        default=int(os.environ.get("KOT_NOSHOW_WINDOW_MINUTES", "60")),
        help="開始時刻から何分以内を未出勤チェック対象とするか（デフォルト: 60分）",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("KOT_NOSHOW_STATE_FILE", str(Path(__file__).resolve().parent / ".kot_noshow_state.json")),
        help="通知済み重複抑止用の状態ファイルパス",
    )
    args = parser.parse_args()

    mask_pii = os.environ.get("MASK_PII_LOGS", "").strip().lower() in ("1", "true", "yes")
    gas_url = os.environ.get("GAS_API_URL", "").strip()
    api_token = os.environ.get("API_TOKEN", "").strip()
    vapid_subject = os.environ.get("VAPID_SUBJECT", "").strip()
    base_url = get_cybozu_base_url()
    folder_id = os.environ.get("CYBOZU_OPLUS_FOLDER_ID", "17636").strip()
    dashboard_id = os.environ.get("OPLUS_DASHBOARD_ID", "").strip()
    branches_raw = os.environ.get("OPLUS_BRANCHES_JSON", "").strip()

    if not gas_url or not api_token or not dashboard_id or not branches_raw:
        sys.exit("エラー: 必要な環境変数（GAS_API_URL / API_TOKEN / OPLUS_DASHBOARD_ID / OPLUS_BRANCHES_JSON）が未設定です。")
    branches: dict[str, str] = json.loads(branches_raw)

    now_jst = datetime.now(JST)
    now_hm = now_jst.strftime("%H:%M")
    now_ts = int(now_jst.timestamp())

    # 1. Oplus 対象各店舗から「勤務開始時刻〜window_minutes以内」の稼働シフトを抽出
    osess = get_oplus_session(base_url, folder_id)
    candidates: list[dict] = []
    dates_needed: set[str] = set()

    for branch_id, branch_name in branches.items():
        try:
            users_map = fetch_branch_users(osess, dashboard_id, branch_id)
            slots = fetch_branch_slots(osess, branch_id, now_jst)
        except Exception as exc:
            print(f"[WARN] Oplus取得失敗: {type(exc).__name__}" if mask_pii else f"[WARN] Oplus取得失敗 {branch_name}: {exc}")
            continue

        for slot in slots:
            if str(slot.get("branchId", "")) != str(branch_id):
                continue
            win = extract_active_shift_window(slot, now_jst)
            if not win:
                continue
            start_dt = datetime.fromisoformat(win[0]).astimezone(JST)
            elapsed_min = (now_jst - start_dt).total_seconds() / 60.0
            if not (args.grace_minutes <= elapsed_min <= args.window_minutes):
                continue

            uid = str(slot.get("userId", "")).strip()
            ou = users_map.get(uid)
            if not ou or ou.get("IsFake"):
                continue

            code4 = normalize_emp_id(ou.get("EmployeeID", ""))
            disp_name = str(ou.get("DisplayName", "")).strip() or uid
            shift_date = start_dt.strftime("%Y-%m-%d")
            dates_needed.add(shift_date)
            candidates.append(
                {
                    "branchId": branch_id,
                    "storeName": branch_name,
                    "code4": code4,
                    "staffName": disp_name,
                    "normName": normalize_name(disp_name),
                    "shiftDate": shift_date,
                    "startHm": start_dt.strftime("%H:%M"),
                    "startIso": start_dt.isoformat(),
                    "elapsedMin": int(elapsed_min),
                }
            )

    if not candidates:
        print(f"[{now_jst.strftime('%Y-%m-%d %H:%M JST')}] 開始直後（{args.grace_minutes}〜{args.window_minutes}分以内）の監視対象シフト=0件")
        return

    # 2. 該当日の KOT 出勤打刻をハイブリッド取得（WebAPI優先 → 禁止時間帯/障害時は管理画面）
    punches_by_date: dict[str, tuple[str, dict[str, list[str]], dict[str, list[str]]]] = {}
    for d_str in sorted(dates_needed):
        punches_by_date[d_str] = fetch_kot_punches_hybrid(d_str, now_jst, mask_pii)

    # 3. 未出勤スタッフを抽出（重複抑止状態ファイルと照合）
    state_path = Path(args.state_file)
    state = load_state(state_path)
    missing_list: list[dict] = []
    punched_count = 0
    already_notified_count = 0

    for c in candidates:
        mode_used, by_code, by_name = punches_by_date[c["shiftDate"]]
        punches = (by_code.get(c["code4"]) if c["code4"] else None) or by_name.get(c["normName"]) or []
        if punches:
            punched_count += 1
            if not mask_pii:
                print(f"  [出勤確認OK/{mode_used}] {c['code4']} {c['staffName']} @ {c['storeName']} ({c['startHm']}開始 / 打刻:{punches[0]})")
            continue

        dedup_key = f"{c['shiftDate']}|{c['branchId']}|{c['code4'] or c['normName']}|{c['startHm']}"
        if dedup_key in state:
            already_notified_count += 1
            if not mask_pii:
                print(f"  [通知済スキップ] {c['code4']} {c['staffName']} @ {c['storeName']} ({c['startHm']}開始)")
            continue

        c["dedupKey"] = dedup_key
        c["modeUsed"] = mode_used
        missing_list.append(c)

    modes = sorted({v[0] for v in punches_by_date.values()})
    print(
        f"[{now_jst.strftime('%Y-%m-%d %H:%M JST')}] KOT未出勤チェック(mode={','.join(modes)}): "
        f"対象={len(candidates)} / 出勤済={punched_count} / 未出勤新規={len(missing_list)} / 通知済={already_notified_count}"
    )

    if not missing_list:
        return

    # 4. GAS から現在の担当管理者（テスト期間24時間固定担当者／本番は夜間当番・昼間担当者）の Push 購読情報を取得
    plan = call_gas(gas_url, api_token, {"action": "getEscalationPlan"})
    target_admins = plan.get("adminRecipients") or []
    if not target_admins:
        print("[WARN] 未出勤対象がありますが、担当管理者のPush購読端末が未登録です。")
        return

    sent_count = 0
    with resolve_vapid_key_path(args.dry_run) as key_path_str:
        for idx, item in enumerate(missing_list, 1):
            label = f"noshow#{idx}" if mask_pii else f"{item['code4']} {item['staffName']}（{item['storeName']} / {item['startHm']}開始）"
            payload = {
                "kind": "noshow",
                "title": f"⚠️【未出勤】{item['staffName']}（{item['storeName']}）",
                "body": f"{item['startHm']}開始予定ですが、KING OF TIMEの出勤打刻が確認できません（現在{now_hm}）。状況を確認してください。",
                "url": f"./?from=noshow&ts={now_ts}",
                "sentAt": now_jst.isoformat(),
            }
            any_ok = False
            for a_idx, adm in enumerate(target_admins, 1):
                adm_disp = f"admin#{a_idx}" if mask_pii else adm["adminName"]
                if args.dry_run:
                    print(f"  [DRY-RUN 未出勤通知] -> {adm_disp} | {label}")
                    any_ok = True
                    continue
                try:
                    send_push(adm["subscription"], payload, key_path_str, vapid_subject)
                    print(f"  [OK 未出勤通知] -> {adm_disp} | {label}")
                    any_ok = True
                except WebPushException as exc:
                    print(f"  [NG 未出勤通知] -> {adm_disp} | {label} -> {type(exc).__name__}")
            if any_ok:
                sent_count += 1
                if not args.dry_run:
                    state[item["dedupKey"]] = now_jst.isoformat()

    if not args.dry_run and sent_count > 0:
        save_state(state_path, state, now_jst)
        print(f"未出勤アラート送信・重複抑止記録完了: {sent_count}件")


if __name__ == "__main__":
    main()
