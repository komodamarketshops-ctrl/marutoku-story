"""丸徳マーケットのInstagramストーリーズに営業時間の画像を自動投稿する。

cron-job.org が毎日10:58と14:58（日本時間）にGitHub Actionsを起動し、
今日の投稿時刻（平日15時・土日祝11時）の直前なら、時刻まで待ってから投稿する。
GitHub自体の定時実行は遅れることがあるので予備として残し、同じ判定で動かす。
画像は images/ のJPEGを1日1枚、ファイル名順に使う。

使い方:
  python post_story.py                    定時実行（投稿時刻の直前なら待って投稿、それ以外は何もしない）
  python post_story.py --dry-run          今日〜2週間分の予定を表示するだけ（投稿しない）
  python post_story.py --now --force      今すぐ投稿（テスト用）
"""
import argparse
import datetime as dt
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import jpholiday
import requests

JST = ZoneInfo("Asia/Tokyo")
GRAPH = "https://graph.facebook.com/v23.0"
BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
EXTRA_DIR = BASE_DIR / "images_extra"
LOG_FILE = BASE_DIR / "posts.log"

WEEKDAY_TIME = dt.time(15, 0)
HOLIDAY_TIME = dt.time(11, 0)
ROTATION_START = dt.date(2026, 1, 1)  # この日を1枚目として順番に回す

# 店休日。いつもの画像は投稿しない（"YYYY-MM-DD" の形で追加する）
# EXTRA_POSTS にもある日は、その画像だけを投稿する
CLOSED_DAYS = {
    "2026-12-31",
    "2027-01-01",
    "2027-01-02",
}

# いつもの画像に続けて追加で投稿する日。画像は images_extra/ に置く
EXTRA_POSTS = {
    "2026-12-27": "yearend_1.jpg",
    "2026-12-28": "yearend_2.jpg",
    "2026-12-29": "yearend_3.jpg",
    "2026-12-30": "yearend_1.jpg",
    "2026-12-31": "yearend_2.jpg",
    "2027-01-01": "yearend_3.jpg",
    "2027-01-02": "yearend_1.jpg",
}
EARLY_WINDOW = dt.timedelta(minutes=40)  # これより前に起動されたら、まだ早いので何もしない
LATE_WINDOW = dt.timedelta(minutes=90)  # これより遅れたら投稿せず、失敗として知らせる
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # Instagramの上限


def is_closed(day):
    return day.isoformat() in CLOSED_DAYS


def is_holiday(day):
    return day.weekday() >= 5 or jpholiday.is_holiday(day)


def post_time_for(day):
    return HOLIDAY_TIME if is_holiday(day) else WEEKDAY_TIME


def decide(now):
    """定時実行で何をするか決める。("early" | "wait" | "late", 今日の投稿予定時刻)"""
    target = dt.datetime.combine(now.date(), post_time_for(now.date()), JST)
    if now < target - EARLY_WINDOW:
        return "early", target
    if now > target + LATE_WINDOW:
        return "late", target
    return "wait", target


def list_images():
    images = sorted(p for p in IMAGES_DIR.glob("*") if p.suffix.lower() in (".jpg", ".jpeg"))
    if not images:
        sys.exit("images/ にJPEG画像がありません")
    return images


def pick_image(day, images):
    return images[(day - ROTATION_START).days % len(images)]


def extra_image_for(day):
    name = EXTRA_POSTS.get(day.isoformat())
    if not name:
        return None
    image = EXTRA_DIR / name
    if not image.exists():
        sys.exit(f"images_extra/{name} が見つかりません")
    return image


def image_url(image):
    folder = image.parent.name
    repo = os.environ.get("GITHUB_REPOSITORY")
    ref = os.environ.get("GITHUB_SHA", "main")
    if not repo:
        return f"(GitHub上で実行したときのURL)/{folder}/{image.name}"
    return f"https://raw.githubusercontent.com/{repo}/{ref}/{folder}/{quote(image.name)}"


def already_posted(day):
    return LOG_FILE.exists() and f"{day.isoformat()} 投稿" in LOG_FILE.read_text(encoding="utf-8")


def log(message):
    stamp = dt.datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    line = f"{stamp} {message}"
    print(line)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def check(response):
    if not response.ok:
        sys.exit(f"Instagram APIエラー ({response.status_code}): {response.text}")
    return response.json()


def publish_story(url, ig_user_id, token):
    container = check(requests.post(
        f"{GRAPH}/{ig_user_id}/media",
        data={"image_url": url, "media_type": "STORIES", "access_token": token},
        timeout=60,
    ))["id"]

    for _ in range(36):
        status = check(requests.get(
            f"{GRAPH}/{container}",
            params={"fields": "status_code", "access_token": token},
            timeout=30,
        )).get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            sys.exit(f"画像の取り込みに失敗しました (status={status})")
        time.sleep(5)
    else:
        sys.exit("画像の取り込みが3分以内に終わりませんでした")

    return check(requests.post(
        f"{GRAPH}/{ig_user_id}/media_publish",
        data={"creation_id": container, "access_token": token},
        timeout=60,
    ))["id"]


def dry_run(images):
    today = dt.datetime.now(JST).date()
    print(f"画像 {len(images)} 枚: " + ", ".join(p.name for p in images))
    for p in images:
        if p.stat().st_size > MAX_IMAGE_BYTES:
            print(f"  ※ {p.name} は8MBを超えています")
    print()
    for i in range(14):
        day = today + dt.timedelta(days=i)
        label = "土日祝" if is_holiday(day) else "平日"
        name = jpholiday.is_holiday_name(day)
        extra = f"（{name}）" if name else ""
        extra_image = extra_image_for(day)
        if is_closed(day):
            print(f"{day:%m/%d}({'月火水木金土日'[day.weekday()]}) 店休日 "
                  + (f"{post_time_for(day):%H:%M}  {extra_image.name} のみ" if extra_image else "投稿なし"))
            continue
        print(f"{day:%m/%d}({'月火水木金土日'[day.weekday()]}) {label}{extra} "
              f"{post_time_for(day):%H:%M}  {pick_image(day, images).name}"
              + (f" ＋ 追加 {extra_image.name}" if extra_image else ""))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--now", action="store_true", help="時刻・曜日を無視してすぐ投稿")
    parser.add_argument("--force", action="store_true", help="今日すでに投稿済みでも投稿")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    images = list_images()
    if args.dry_run:
        dry_run(images)
        return

    today = dt.datetime.now(JST).date()
    if already_posted(today) and not args.force:
        print("今日はすでに投稿済みです")
        return

    closed = is_closed(today)
    extra_image = extra_image_for(today)  # 投稿前に確認し、画像がなければ何も投稿せずに止める
    if not args.now:
        if closed and not extra_image:
            print("今日は店休日なので投稿しません")
            return
        action, target = decide(dt.datetime.now(JST))
        if action == "early":
            print(f"今日の投稿は {target:%H:%M} なので、この起動では何もしません")
            return
        if action == "late":
            sys.exit(f"今日の投稿時刻 {target:%H:%M} を過ぎても起動されなかったため、今日は投稿しませんでした")
        wait = (target - dt.datetime.now(JST)).total_seconds()
        if wait > 0:
            print(f"{target:%H:%M} まで {int(wait)} 秒待ちます")
            time.sleep(wait)

    ig_user_id = os.environ.get("IG_USER_ID")
    token = os.environ.get("IG_ACCESS_TOKEN")
    if not ig_user_id or not token:
        sys.exit("IG_USER_ID と IG_ACCESS_TOKEN を設定してください")

    if closed and extra_image:
        media_id = publish_story(image_url(extra_image), ig_user_id, token)
        log(f"{today.isoformat()} 投稿 {extra_image.name} 店休日 (media_id={media_id})")
        return

    image = pick_image(today, images)
    media_id = publish_story(image_url(image), ig_user_id, token)
    log(f"{today.isoformat()} 投稿 {image.name} (media_id={media_id})")

    if extra_image:
        media_id = publish_story(image_url(extra_image), ig_user_id, token)
        log(f"{today.isoformat()} 追加投稿 {extra_image.name} (media_id={media_id})")


if __name__ == "__main__":
    main()
