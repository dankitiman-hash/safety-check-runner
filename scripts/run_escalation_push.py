#!/usr/bin/env python3
"""
安否確認システム v2.1 統合通知エンジン
  - 定期確認エスカレーション（60分通常通知 → +10分後再通知 → +10分後 夜間担当者へ緊急通報）
  - スライド式緊急連絡（SOS）→ 24時間いつでも「管理者マスタ全員」へ即時一斉通知

定期実行の目安: 1分〜5分おきに実行（タスクスケジューラ / cron / Antigravity定期トリガー）

使い方:
  python3 run_escalation_push.py           # 本番実行
  python3 run_escalation_push.py --dry-run # 送信せず対象だけ確認
"""

import argparse
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv
from pywebpush import webpush, WebPushException

JST = timezone(timedelta(hours=9))


@contextmanager
def resolve_vapid_key_path(dry_run: bool):
    """VAPID秘密鍵を環境変数 VAPID_PRIVATE_KEY_PEM またはファイルパスから安全に解決する。"""
    pem_raw = os.environ.get("VAPID_PRIVATE_KEY_PEM", "").strip()
    if pem_raw:
        # GitHub Secrets等で \n がエスケープされている場合も復元
        pem_text = pem_raw.replace("\\n", "\n")
        if not pem_text.endswith("\n"):
            pem_text += "\n"
        fd, tmp_path = tempfile.mkstemp(prefix="vapid_", suffix=".pem")
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(pem_text)
            yield tmp_path
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return

    vapid_key = os.environ.get("VAPID_PRIVATE_KEY_PATH", "./vapid_private.pem").strip()
    key_path = Path(vapid_key)
    if not key_path.is_absolute():
        key_path = Path(__file__).resolve().parent / key_path
    if not dry_run and not key_path.exists():
        sys.exit(f"エラー: VAPID秘密鍵が見つかりません（VAPID_PRIVATE_KEY_PEM 未設定、ファイル不在: {key_path}）")
    yield str(key_path)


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


def send_push(subscription: dict, payload: dict, vapid_key: str, vapid_subject: str) -> None:
    webpush(
        subscription_info=subscription,
        data=json.dumps(payload, ensure_ascii=False),
        vapid_private_key=vapid_key,
        vapid_claims={"sub": vapid_subject},
        ttl=1800,
        headers={"Urgency": "high"},
    )


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    parser = argparse.ArgumentParser(description="3段階エスカレーション＋緊急SOS Web Push 統合実行")
    parser.add_argument("--dry-run", action="store_true", help="送信せず判定結果のみ表示")
    args = parser.parse_args()

    gas_url = os.environ.get("GAS_API_URL", "").strip()
    api_token = os.environ.get("API_TOKEN", "").strip()
    vapid_subject = os.environ.get("VAPID_SUBJECT", "").strip()
    if not gas_url or not api_token:
        sys.exit("エラー: GAS_API_URL または API_TOKEN が設定されていません。")
    if not args.dry_run and not vapid_subject:
        sys.exit("エラー: VAPID_SUBJECT が設定されていません。")

    with resolve_vapid_key_path(args.dry_run) as key_path_str:
        _run_with_key(args, gas_url, api_token, key_path_str, vapid_subject)


def _run_with_key(args, gas_url: str, api_token: str, key_path: str, vapid_subject: str) -> None:
    plan = call_gas(gas_url, api_token, {"action": "getEscalationPlan"})
    now_jst = datetime.now(JST)
    now_hm = now_jst.strftime("%H:%M")
    now_ts = int(now_jst.timestamp())

    first_list = plan.get("firstNotifications", [])
    remind_list = plan.get("reminders", [])
    emg_list = plan.get("emergencies", [])
    sos_list = plan.get("sosAlerts", [])
    night_admins = plan.get("adminRecipients", [])
    all_admins = plan.get("allAdminRecipients", [])
    target_admin_name = plan.get("targetAdminName", "管理者")
    disaster_needed = bool(plan.get("disasterPushNeeded"))
    all_staff_subs = plan.get("allStaffSubscribers", [])
    disaster_info = plan.get("disaster") or {}

    mask_pii = os.environ.get("MASK_PII_LOGS", "").strip().lower() in ("1", "true", "yes")
    admin_label = "[MASKED]" if mask_pii else target_admin_name
    print(
        f"[{now_hm} JST] 災害一斉={'ON(' + str(len(all_staff_subs)) + '名)' if disaster_needed else 'OFF'} / "
        f"SOS={len(sos_list)} / 1回目={len(first_list)} / "
        f"再通知={len(remind_list)} / 夜間緊急={len(emg_list)} "
        f"(夜間通報対象={'ON' if plan.get('emergencyWindowActive') else 'OFF'}, "
        f"担当={admin_label}({len(night_admins)}台), 管理者全員={len(all_admins)}台)"
    )

    # -1) 大規模災害時 一斉安否確認 Push（勤務外含む登録スタッフ全員へ一斉送信）
    if disaster_needed and all_staff_subs:
        d_msg = disaster_info.get("message") or "大きな地震（災害）が発生しました。無事な方はアプリを開き【無事です（安否確認）】ボタンを押してください。"
        d_payload = {
            "kind": "disaster",
            "title": f"🌋【災害・一斉安否確認】{now_hm} 無事を報告してください",
            "body": d_msg,
            "url": f"./index.html?from=disaster&ts={now_ts}",
            "sentAt": now_jst.isoformat(),
        }
        d_ok = 0
        for idx, st in enumerate(all_staff_subs, 1):
            label = f"staff#{idx}" if mask_pii else f"{st['staffId']} {st['staffName']}"
            if args.dry_run:
                print(f"  [DRY-RUN 災害一斉] {label}")
                d_ok += 1
                continue
            try:
                send_push(st["subscription"], d_payload, str(key_path), vapid_subject)
                print(f"  [OK 災害一斉] {label}")
                d_ok += 1
            except WebPushException as exc:
                print(f"  [NG 災害一斉] {label} -> {type(exc).__name__}")
        if not args.dry_run and d_ok > 0:
            call_gas(gas_url, api_token, {"action": "markDisasterPushSent"})
            print(f"災害一斉Push送信完了（{d_ok}名）をスプレッドシートへ記録しました。")

    sent_first: list[str] = []
    sent_remind: list[str] = []
    sent_emg: list[str] = []
    sent_sos: list[str] = []

    # 0) 最優先：スライド式 緊急連絡（SOS）→ 管理者全員へ一斉通知（24時間対応）
    for idx, s in enumerate(sos_list, 1):
        label = f"sos#{idx}" if mask_pii else f"{s['staffId']} {s['staffName']}（{s['storeName']} / {s['reason']}）"
        if not all_admins:
            print(f"  [WARN] SOS発報中ですが管理者マスタにPush登録済み端末がありません: {label}")
            continue
        payload = {
            "kind": "sos",
            "title": f"🆘【緊急連絡 SOS】{s['staffName']}（{s['storeName']}）",
            "body": f"内容: {s['reason']}（{s['sosDisplay']}発報）\n管理者全員へ一斉通知しています。至急対応してください！",
            "url": f"./?from=sos&ts={now_ts}",
            "sentAt": now_jst.isoformat(),
        }
        any_ok = False
        for a_idx, adm in enumerate(all_admins, 1):
            adm_disp = f"admin#{a_idx}" if mask_pii else adm["adminName"]
            if args.dry_run:
                print(f"  [DRY-RUN SOS] -> 管理者:{adm_disp} | {label}")
                any_ok = True
                continue
            try:
                send_push(adm["subscription"], payload, str(key_path), vapid_subject)
                print(f"  [OK SOS] -> 管理者:{adm_disp} | {label}")
                any_ok = True
            except WebPushException as exc:
                print(f"  [NG SOS] -> 管理者:{adm_disp} | {type(exc).__name__}")
        if any_ok:
            sent_sos.append(s["staffId"])

    burst_queue: list[tuple[str, dict, dict]] = []

    # 1) Stage 1: 1時間経過 → スタッフへ通常確認通知（ユニークタグ＋4秒後に2連発追い通知）
    for idx, item in enumerate(first_list, 1):
        label = f"first#{idx}" if mask_pii else f"{item['staffId']} {item['staffName']}（{item['storeName'] or '未設定'}）"
        store_label = item["storeName"] or "店舗未設定"
        payload1 = {
            "kind": "normal",
            "title": f"🔔【安否確認】{now_hm} 確認をお願いします",
            "body": f"{item['staffName']}さん（{store_label}）\nタップして【確認】ボタンを押してください。",
            "url": f"./index.html?from=push&ts={now_ts}",
            "tag": f"safety-check-{now_ts}-1",
            "sentAt": now_jst.isoformat(),
        }
        payload2 = {
            "kind": "normal",
            "title": f"🔔【安否確認・確認依頼】{now_hm} 【確認】を押してください！",
            "body": f"{item['staffName']}さん（{store_label}）\nまだ確認が押されていません。タップして【確認】ボタンを押してください。",
            "url": f"./index.html?from=push&ts={now_ts}",
            "tag": f"safety-check-{now_ts}-2",
            "sentAt": now_jst.isoformat(),
        }
        if args.dry_run:
            print(f"  [DRY-RUN 1回目(2連発)] {label}")
            sent_first.append(item["staffId"])
            continue
        try:
            send_push(item["subscription"], payload1, str(key_path), vapid_subject)
            print(f"  [OK 1回目-1発目] {label}")
            sent_first.append(item["staffId"])
            burst_queue.append((f"1回目-2発目:{label}", item["subscription"], payload2))
        except WebPushException as exc:
            print(f"  [NG 1回目] {label} -> {type(exc).__name__}")

    # 2) Stage 2以降: 1回目から10分経過／緊急通報後の10分ごと継続通知（⚠️・ユニークタグ＋4秒後に2連発追い通知）
    for idx, item in enumerate(remind_list, 1):
        label = f"remind#{idx}" if mask_pii else f"{item['staffId']} {item['staffName']}（{item['storeName'] or '未設定'}）"
        store_label = item["storeName"] or "店舗未設定"
        is_cont = bool(item.get("continuous"))
        tag_prefix = "safety-check-cont" if is_cont else "safety-check-remind"
        payload1 = {
            "kind": "reminder",
            "title": (
                f"⚠️【未確認・継続通知】{now_hm} 至急【確認】を押してください！"
                if is_cont
                else f"⚠️【再通知】{now_hm} 応答がありません！"
            ),
            "body": (
                f"{item['staffName']}さん（{store_label}）\n応答がありません（経過約{item.get('elapsedMinutes', '')}分）。無事であれば今すぐ【確認】ボタンを押してください！"
                if is_cont
                else f"{item['staffName']}さん（{store_label}）\n至急【確認】を押してください。応答がない場合、担当者へ緊急通報されます。"
            ),
            "url": f"./index.html?from=push&ts={now_ts}",
            "tag": f"{tag_prefix}-{now_ts}-1",
            "sentAt": now_jst.isoformat(),
        }
        payload2 = {
            "kind": "reminder",
            "title": (
                f"⚠️【至急・応答なし】{now_hm} 無事なら【確認】を押してください！"
                if is_cont
                else f"⚠️【至急・再通知】{now_hm} 応答がないと管理者へ通報されます！"
            ),
            "body": f"{item['staffName']}さん（{store_label}）\n今すぐタップして【確認】ボタンを押してください！",
            "url": f"./index.html?from=push&ts={now_ts}",
            "tag": f"{tag_prefix}-{now_ts}-2",
            "sentAt": now_jst.isoformat(),
        }
        if args.dry_run:
            print(f"  [DRY-RUN {'継続通知' if is_cont else '再通知'}(2連発)] {label}")
            sent_remind.append(item["staffId"])
            continue
        try:
            send_push(item["subscription"], payload1, str(key_path), vapid_subject)
            print(f"  [OK {'継続通知' if is_cont else '再通知'}-1発目] {label}")
            sent_remind.append(item["staffId"])
            burst_queue.append((f"{'継続通知' if is_cont else '再通知'}-2発目:{label}", item["subscription"], payload2))
        except WebPushException as exc:
            print(f"  [NG {'継続通知' if is_cont else '再通知'}] {label} -> {type(exc).__name__}")

    # 3) Stage 3: 再通知からさらに10分経過 → 対象担当者（テスト期間固定担当者／本番は夜間当番・昼間担当者）へ緊急通報（🚨）
    for idx, item in enumerate(emg_list, 1):
        label = (
            f"emg#{idx}(elapsed={item['elapsedMinutes']}m)"
            if mask_pii
            else f"{item['staffId']} {item['staffName']}（{item['storeName'] or '未設定'} / 経過{item['elapsedMinutes']}分）"
        )
        if not night_admins:
            print(f"  [WARN] 緊急通報対象ですが担当者の管理者Push端末が未登録です: {label}")
            continue
        payload = {
            "kind": "emergency",
            "title": f"🚨【緊急・未確認】{item['staffName']}（{item['storeName'] or '未設定'}）",
            "body": f"再通知後も応答がありません（経過約{item['elapsedMinutes']}分 / 最終確認:{item['lastCheckedDisplay']}）。至急確認してください！",
            "url": f"./?from=emergency&ts={now_ts}",
            "tag": f"safety-emg-{now_ts}-{item['staffId']}",
            "sentAt": now_jst.isoformat(),
        }
        any_ok = False
        for a_idx, adm in enumerate(night_admins, 1):
            adm_disp = f"admin#{a_idx}" if mask_pii else adm["adminName"]
            if args.dry_run:
                print(f"  [DRY-RUN 緊急通報] -> {adm_disp} | {label}")
                any_ok = True
                continue
            try:
                send_push(adm["subscription"], payload, str(key_path), vapid_subject)
                print(f"  [OK 緊急通報] -> {adm_disp} | {label}")
                any_ok = True
            except WebPushException as exc:
                print(f"  [NG 緊急通報] -> {adm_disp} | {type(exc).__name__}")
        if any_ok:
            sent_emg.append(item["staffId"])

    # 重複配信防止のため、1発目の送信記録を先にスプレッドシートへ確定させる
    if not args.dry_run and (sent_first or sent_remind or sent_emg or sent_sos):
        admin_names = ", ".join(a["adminName"] for a in all_admins) or "管理者全員"
        res = call_gas(
            gas_url,
            api_token,
            {
                "action": "markEscalationSent",
                "firstIds": sent_first,
                "reminderIds": sent_remind,
                "emergencyIds": sent_emg,
                "sosIds": sent_sos,
                "emergencyTarget": target_admin_name,
                "sosTarget": admin_names,
            },
        )
        print(f"スプレッドシート記録完了: {res.get('marked')}")

    # 2連発通知（追い鳴動）：4秒後に別タグで2発目を送り、着信のように確実に気づかせる
    if not args.dry_run and burst_queue:
        time.sleep(4)
        for b_label, sub, b_payload in burst_queue:
            try:
                send_push(sub, b_payload, str(key_path), vapid_subject)
                print(f"  [OK {b_label}]")
            except WebPushException as exc:
                print(f"  [NG {b_label}] -> {type(exc).__name__}")


if __name__ == "__main__":
    main()
