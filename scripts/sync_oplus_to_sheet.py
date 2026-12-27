#!/usr/bin/env python3
"""
Oplus 当日シフト → スプレッドシート（勤務中フラグ ON/OFF・店舗名・開始/終了時刻）自動同期スクリプト

機能:
  1. サイボウズ Office メールの指定フォルダから既存の有効な Oplus ログインURLを取得（読み取り専用・再発行しない）
  2. Oplus の対象各店舗からユーザー一覧と当日〜前日/翌日のシフト枠を取得
  3. 現在時刻（JST）がシフト時間内のスタッフを抽出し、スプレッドシート登録済み社員番号と照合
     （EmployeeID の4桁番号優先 → 氏名正規化マッチ）
  4. 勤務開始スタッフを ON（店舗名・開始時刻・終了時刻付き）へ更新、
     対象店舗所属でシフト終了済みのスタッフを自動 OFF へ更新
     ※ すでに ON のスタッフは手動店舗変更を上書きしないよう storeName を保持
     ※ テスト用IDや対象店舗外の手動テストスタッフは自動 OFF しない

必要な環境変数（.env または GitHub Actions Secrets）:
  - GAS_API_URL
  - API_TOKEN
  - CYBOZU_BASE_URL
  - CYBOZU_USERNAME
  - CYBOZU_PASSWORD
  - CYBOZU_OPLUS_FOLDER_ID (例: 17636)
  - OPLUS_DASHBOARD_ID
  - OPLUS_BRANCHES_JSON (例: '{"<branchId>":"店舗名", ...}')

使い方:
  python3 sync_oplus_to_sheet.py --dry-run   # 反映せず判定結果のみ表示
  python3 sync_oplus_to_sheet.py             # GAS API 経由で本番反映
  python3 sync_oplus_to_sheet.py --demo-on 0060 店舗名 8
  python3 sync_oplus_to_sheet.py --demo-off 0060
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
from dotenv import load_dotenv

from sync_cybozu_night_duty import get_cybozu_base_url, login_cybozu

JST = timezone(timedelta(hours=9))
OPLUS_ORIGIN = "https://opluswork.com"


def normalize_name(name: str) -> str:
    s = unicodedata.normalize("NFKC", str(name or ""))
    return re.sub(r"[\s\u3000]+", "", s).strip()


def normalize_emp_id(raw_emp_id: str) -> str:
    """'1612#141' や '60' などから 4桁の社員番号を抽出する。"""
    s = unicodedata.normalize("NFKC", str(raw_emp_id or "")).strip()
    if not s:
        return ""
    head = s.split("#", 1)[0].strip()
    if re.fullmatch(r"\d{1,4}", head):
        return head.zfill(4)
    return head


def call_gas(gas_url: str, api_token: str, payload: dict) -> dict:
    resp = requests.post(
        gas_url,
        headers={"Content-Type": "text/plain;charset=utf-8"},
        data=json.dumps({**payload, "token": api_token}, ensure_ascii=False),
        timeout=30,
        allow_redirects=True,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"GAS API エラー: {data.get('error')}")
    return data


def get_oplus_session(base_url: str, folder_id: str) -> requests.Session:
    """サイボウズメールフォルダ内の既存 Oplus ログインURL（再発行しない）で Oplus セッションを確立する。"""
    opener = login_cybozu(base_url)
    list_url = f"{base_url}/o/ag.cgi?page=MailIndex&fid={folder_id}"
    html = opener.open(list_url, timeout=25).read().decode("utf-8", "replace")
    hrefs = list(
        dict.fromkeys(
            h.replace("&amp;", "&")
            for h in re.findall(r'href="([^"]*page=MailView[^"]*)"', html)
        )
    )
    if not hrefs:
        raise RuntimeError("サイボウズの Oplus フォルダからメール一覧を取得できませんでした。")

    login_url = None
    for u in hrefs[:10]:
        full = f"{base_url}/o/{u}" if not u.startswith("/") else f"{base_url}{u}"
        mail_html = opener.open(full, timeout=25).read().decode("utf-8", "replace")
        m = re.search(r"https://opluswork\.com/[^\s<>\"']+\?t=[^\s<>\"']+", mail_html)
        if m:
            login_url = m.group(0).replace("&amp;", "&")
            break

    if not login_url:
        raise RuntimeError("Oplus の有効なログインURLがフォルダ内に見つかりませんでした。")

    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})
    res = sess.get(login_url, timeout=30, allow_redirects=True)
    res.raise_for_status()
    if "__Host-session2" not in sess.cookies:
        raise RuntimeError("Oplus ログイン後のセッションCookie取得に失敗しました（URL期限切れの可能性）。")
    return sess


def fetch_branch_users(sess: requests.Session, dashboard_id: str, branch_id: str) -> dict[str, dict]:
    """対象店舗の Oplus ユーザー一覧を取得し、str(userId) -> user dict を返す。"""
    users_by_id: dict[str, dict] = {}
    page = 1
    while page <= 10:
        url = f"{OPLUS_ORIGIN}/dashboard/{dashboard_id}/users?c={branch_id}&pagesize=200&page={page}"
        resp = sess.get(url, timeout=25)
        resp.raise_for_status()
        text = resp.text

        # `users: [{...}],` を抽出
        m_users = re.search(r"^\s*users:\s*(\[.*\]),\s*$", text, re.MULTILINE)
        if not m_users:
            if page == 1:
                raise RuntimeError(f"branch={branch_id} のユーザー配列抽出に失敗しました。")
            break
        batch = json.loads(m_users.group(1))
        for u in batch:
            uid = str(u.get("ID", "")).strip()
            if uid:
                users_by_id[uid] = u

        m_total = re.search(r"totalData:\s*(\d+)", text)
        m_per = re.search(r"itemsPerPage:\s*(\d+)", text)
        total = int(m_total.group(1)) if m_total else len(users_by_id)
        per_page = int(m_per.group(1)) if m_per else len(batch) or 25
        if len(users_by_id) >= total or not batch or page * per_page >= total:
            break
        page += 1
    return users_by_id


def fetch_branch_slots(
    sess: requests.Session, branch_id: str, now_jst: datetime
) -> list[dict]:
    """前日〜翌日のシフト枠を取得する（日跨ぎ夜勤・UTC時差を完全にカバー）。"""
    from_gte = (now_jst - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    from_lt = (now_jst + timedelta(days=2)).strftime("%Y-%m-%dT00:00:00Z")
    url = (
        f"{OPLUS_ORIGIN}/dashboard/summary/slots"
        f"?branchID={branch_id}&fromGte={from_gte}&fromLt={from_lt}"
    )
    resp = sess.get(url, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"Oplus slots API エラー (branch={branch_id})")
    return data.get("slots") or []


def _parse_oplus_jst(ts_str: str) -> datetime:
    """
    Oplus の slot['from'] / slot['to'] は末尾に 'Z' が付くが、
    実データは JST 現地時刻そのもの（例: '2026-12-27T09:00:00Z' = JST 09:00）。
    """
    s = str(ts_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+09:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


def extract_active_shift_window(slot: dict, now_jst: datetime) -> tuple[str, str] | None:
    """
    Oplus の slot（type == 0, isFake != True）が現在時刻（JST）に該当する場合、
    (shiftStartAt_iso, shiftEndAt_iso) を返す（非該当は None）。
    """
    if slot.get("type") != 0 or slot.get("isFake"):
        return None

    from_str = slot.get("from")
    to_str = slot.get("to")
    if not from_str or not to_str:
        return None

    start_dt = _parse_oplus_jst(from_str)
    end_dt = _parse_oplus_jst(to_str)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)

    if start_dt <= now_jst < end_dt:
        return (start_dt.isoformat(), end_dt.isoformat())
    return None


def is_slot_active_now(slot: dict, now_jst: datetime) -> bool:
    return extract_active_shift_window(slot, now_jst) is not None


def match_registered_staff(
    oplus_user: dict,
    staff_by_id: dict[str, dict],
    staff_by_name: dict[str, dict],
) -> dict | None:
    emp_id = normalize_emp_id(oplus_user.get("EmployeeID", ""))
    if emp_id and emp_id in staff_by_id:
        return staff_by_id[emp_id]
    norm_name = normalize_name(oplus_user.get("DisplayName", ""))
    if norm_name and norm_name in staff_by_name:
        return staff_by_name[norm_name]
    return None


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="Oplus 当日シフト → GAS スプレッドシート自動同期")
    parser.add_argument("--dry-run", action="store_true", help="GASへ書き込まず判定結果のみ表示")
    parser.add_argument("--demo-on", nargs="+", help="手動テスト用: --demo-on <staffId> <storeName> [hours=8]")
    parser.add_argument("--demo-off", nargs=1, help="手動テスト用: --demo-off <staffId>")
    args = parser.parse_args()

    gas_url = os.environ.get("GAS_API_URL", "").strip()
    api_token = os.environ.get("API_TOKEN", "").strip()
    if not gas_url or not api_token:
        sys.exit("エラー: GAS_API_URL または API_TOKEN が設定されていません。")

    now_jst = datetime.now(JST)

    # 手動デモモード
    if args.demo_on:
        staff_id = args.demo_on[0]
        store = args.demo_on[1] if len(args.demo_on) >= 2 else ""
        hours = float(args.demo_on[2]) if len(args.demo_on) >= 3 else 8.0
        item = {
            "staffId": staff_id,
            "onDuty": True,
            "storeName": store,
            "shiftStartAt": now_jst.isoformat(),
            "shiftEndAt": (now_jst + timedelta(hours=hours)).isoformat(),
        }
        res = call_gas(gas_url, api_token, {"action": "updateShiftStatus", "updates": [item]})
        print(f"GAS手動ONテスト完了: {res}")
        return

    if args.demo_off:
        staff_id = args.demo_off[0]
        item = {"staffId": staff_id, "onDuty": False, "storeName": ""}
        res = call_gas(gas_url, api_token, {"action": "updateShiftStatus", "updates": [item]})
        print(f"GAS手動OFFテスト完了: {res}")
        return

    # 本番 Oplus 自動同期
    base_url = get_cybozu_base_url()
    folder_id = os.environ.get("CYBOZU_OPLUS_FOLDER_ID", "17636").strip()
    dashboard_id = os.environ.get("OPLUS_DASHBOARD_ID", "").strip()
    branches_raw = os.environ.get("OPLUS_BRANCHES_JSON", "").strip()
    if not dashboard_id or not branches_raw:
        sys.exit("エラー: OPLUS_DASHBOARD_ID または OPLUS_BRANCHES_JSON が設定されていません。")
    branches: dict[str, str] = json.loads(branches_raw)

    # 1. GASから登録済みスタッフ一覧と現在の勤務中状態を取得
    dash = call_gas(gas_url, api_token, {"action": "getAdminDashboard"})
    registered_staff: list[dict] = dash.get("disasterStaff") or []
    staff_by_id: dict[str, dict] = {
        str(s.get("staffId", "")).strip(): s for s in registered_staff if s.get("staffId")
    }
    staff_by_name: dict[str, dict] = {
        normalize_name(s.get("staffName", "")): s
        for s in registered_staff
        if normalize_name(s.get("staffName", ""))
    }

    # 2. Oplusセッション確立 → 各対象店舗のユーザー・シフト取得
    osess = get_oplus_session(base_url, folder_id)

    managed_staff_ids: set[str] = set()
    active_by_staff_id: dict[str, dict] = {}
    unmatched_active: list[str] = []
    all_branches_ok = True

    for branch_id, branch_name in branches.items():
        try:
            users_map = fetch_branch_users(osess, dashboard_id, branch_id)
            slots = fetch_branch_slots(osess, branch_id, now_jst)
        except Exception as exc:
            all_branches_ok = False
            mask_pii = os.environ.get("MASK_PII_LOGS", "").strip().lower() in ("1", "true", "yes")
            if mask_pii:
                print(f"[WARN] 拠点取得失敗: {type(exc).__name__}")
            else:
                print(f"[WARN] 拠点取得失敗 {branch_name} ({branch_id}): {exc}")
            continue

        # この対象店舗に所属する登録済みスタッフを記録（シフト終了時の自動OFF対象判定に使用）
        for u in users_map.values():
            if u.get("IsFake"):
                continue
            matched = match_registered_staff(u, staff_by_id, staff_by_name)
            if matched:
                managed_staff_ids.add(matched["staffId"])

        for slot in slots:
            # 他店舗クローン枠を除外し、自店舗枠のみ採用
            if str(slot.get("branchId", "")) != str(branch_id):
                continue
            window = extract_active_shift_window(slot, now_jst)
            if not window:
                continue
            uid = str(slot.get("userId", "")).strip()
            ou = users_map.get(uid)
            if not ou or ou.get("IsFake"):
                continue
            matched = match_registered_staff(ou, staff_by_id, staff_by_name)
            if not matched:
                unmatched_active.append(f"{ou.get('DisplayName', uid)}@{branch_name}")
                continue
            sid = matched["staffId"]
            start_iso, end_iso = window
            # 同一スタッフに複数枠が重なる場合は終了時刻が遅い方を採用
            prev = active_by_staff_id.get(sid)
            if not prev or end_iso > prev["shiftEndAt"]:
                active_by_staff_id[sid] = {
                    "staffId": sid,
                    "staffName": matched["staffName"],
                    "storeName": branch_name,
                    "shiftStartAt": start_iso,
                    "shiftEndAt": end_iso,
                }

    # 3. GAS更新ペイロード構築
    updates: list[dict] = []
    # 3a) 現在勤務中のスタッフを ON（既存ONの場合は手動店舗変更を上書きしないよう storeName 省略）
    for sid, info in sorted(active_by_staff_id.items()):
        cur = staff_by_id[sid]
        already_on = bool(cur.get("onDuty"))
        updates.append(
            {
                "staffId": sid,
                "onDuty": True,
                "storeName": "" if already_on else info["storeName"],
                "shiftStartAt": info["shiftStartAt"],
                "shiftEndAt": info["shiftEndAt"],
            }
        )

    # 3b) 全店舗正常取得できた場合のみ、対象店舗所属でシフト終了済みのスタッフを自動 OFF
    turned_off: list[str] = []
    if all_branches_ok:
        for sid in sorted(managed_staff_ids):
            if sid.upper().startswith("TEST"):
                continue
            cur = staff_by_id[sid]
            if cur.get("onDuty") and sid not in active_by_staff_id:
                updates.append(
                    {
                        "staffId": sid,
                        "onDuty": False,
                        "storeName": "",
                    }
                )
                turned_off.append(f"{sid} {cur.get('staffName', '')}")

    mask_pii = os.environ.get("MASK_PII_LOGS", "").strip().lower() in ("1", "true", "yes")
    print(
        f"[{now_jst.strftime('%Y-%m-%d %H:%M JST')}] "
        f"branches={len(branches)} / managed={len(managed_staff_ids)} / "
        f"active={len(active_by_staff_id)} / auto_off={len(turned_off)} / "
        f"unmatched_active={len(unmatched_active)}"
    )
    if not mask_pii:
        for sid, info in sorted(active_by_staff_id.items()):
            cur_flag = "継続ON" if staff_by_id[sid].get("onDuty") else "新規ON"
            s_hm = info["shiftStartAt"][11:16]
            e_hm = info["shiftEndAt"][11:16]
            print(f"  [{cur_flag}] {sid} {info['staffName']} @ {info['storeName']} ({s_hm}〜{e_hm})")
        for label in turned_off:
            print(f"  [自動OFF] {label}")
        if unmatched_active:
            print(f"  [未登録シフト中(参考)] {', '.join(unmatched_active)}")

    if args.dry_run:
        print("DRY-RUN のため GAS への書き込みはスキップしました。")
        return

    if not updates:
        print("更新対象なし（GAS書き込みスキップ）。")
        return

    res = call_gas(gas_url, api_token, {"action": "updateShiftStatus", "updates": updates})
    print(f"GAS同期完了: updatedCount={res.get('updatedCount')}")


if __name__ == "__main__":
    main()
