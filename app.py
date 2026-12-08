import os
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request
from instagrapi import Client
from instagrapi.exceptions import (
    BadPassword,
    ChallengeRequired,
    ClientNeedsUpgradeError,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorRequired,
)

app = Flask(__name__)

SESSION_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions")

PERIOD_CONFIG = {
    "1m": {"label": "過去1か月", "days": 30, "limit": 150},
    "6m": {"label": "過去半年", "days": 180, "limit": 300},
    "1y": {"label": "過去1年", "days": 365, "limit": 500},
    "all": {"label": "全期間", "days": None, "limit": 500},
}

DEMO_MULTIPLIER = {
    "1m": 1.0,
    "6m": 4.2,
    "1y": 7.5,
    "all": 12.0,
}


def build_demo_ranking(period="1m", include_groups=False):
    mult = DEMO_MULTIPLIER.get(period, 1.0)
    base_items = [
        {"name": "haruka_0312", "is_group": False, "me": 68, "other": 74, "text": 102, "video": 34, "call": 6},
        {"name": "ren_soccer24", "is_group": False, "me": 51, "other": 49, "text": 64, "video": 32, "call": 4},
        {"name": "ゼミ連絡グループ", "is_group": True, "me": 29, "other": 63, "text": 78, "video": 12, "call": 2},
        {"name": "mio_cafe", "is_group": False, "me": 34, "other": 41, "text": 55, "video": 18, "call": 2},
        {"name": "kaito_tky", "is_group": False, "me": 22, "other": 19, "text": 25, "video": 15, "call": 1},
    ]
    results = []
    for item in base_items:
        if item["is_group"] and not include_groups:
            continue
        me_cnt = max(1, round(item["me"] * mult))
        other_cnt = max(1, round(item["other"] * mult))
        total = me_cnt + other_cnt
        text_cnt = round(item["text"] * mult)
        video_cnt = round(item["video"] * mult)
        call_cnt = max(0, total - text_cnt - video_cnt)
        results.append({
            "name": item["name"],
            "is_group": item["is_group"],
            "total": total,
            "hit_limit": total >= 1000,
            "me": me_cnt,
            "other": other_cnt,
            "my_pct": round((me_cnt / total) * 100),
            "other_pct": round((other_cnt / total) * 100),
            "text_count": text_cnt,
            "video_count": video_cnt,
            "call_count": call_cnt,
        })
    results.sort(key=lambda x: x["total"], reverse=True)
    return results


def apply_modern_device(cl):
    cl.set_device({
        "app_version": "412.0.0.45.88",
        "android_version": 34,
        "android_release": "14",
        "dpi": "480dpi",
        "resolution": "1080x2400",
        "manufacturer": "Google",
        "device": "husky",
        "model": "Pixel 8 Pro",
        "cpu": "tensor",
        "version_code": "825000000",
    })
    cl.set_user_agent()


def get_session_path(username):
    safe_name = "".join(c for c in username if c.isalnum() or c in ("_", "."))
    if not safe_name:
        safe_name = "default_user"
    return os.path.join(SESSION_DIR, "{}.json".format(safe_name))


def create_authenticated_client(username, password, verification_code=""):
    os.makedirs(SESSION_DIR, exist_ok=True)
    session_path = get_session_path(username)

    cl = Client()
    cl.delay_range = [0.8, 1.5]
    apply_modern_device(cl)

    if os.path.exists(session_path) and not verification_code:
        try:
            cl.load_settings(session_path)
            apply_modern_device(cl)
            cl.get_timeline_feed()
            return cl
        except Exception:
            cl = Client()
            cl.delay_range = [0.8, 1.5]
            apply_modern_device(cl)

    if verification_code:
        cl.login(username, password, verification_code=verification_code)
    else:
        cl.login(username, password)

    cl.dump_settings(session_path)
    return cl


def classify_message(msg):
    item_type = (getattr(msg, "item_type", "") or "").lower()

    if item_type == "text":
        return "text"

    if item_type in ("clip", "media_share", "felix_share"):
        return "video"

    if item_type in ("media", "raven_media"):
        media_obj = getattr(msg, "media", None)
        media_type = getattr(media_obj, "media_type", None) if media_obj else None
        if media_type == 2:
            return "video"
        return None

    if item_type == "video_call_event":
        call_event = getattr(msg, "video_call_event", None)
        action = ""
        if isinstance(call_event, dict):
            action = str(call_event.get("action", "")).lower()
        elif call_event is not None:
            action = str(getattr(call_event, "action", "")).lower()
        if "end" in action:
            return None
        return "call"

    return None


def fetch_dm_ranking(
    username,
    password,
    period="1m",
    verification_code="",
    include_groups=False,
    thread_limit=8,
):
    cfg = PERIOD_CONFIG.get(period, PERIOD_CONFIG["1m"])
    msg_limit = cfg["limit"]
    days = cfg["days"]

    start_time = time.monotonic()
    cl = create_authenticated_client(username, password, verification_code=verification_code)

    my_id = str(cl.user_id)
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days) if days is not None else None

    threads = cl.direct_threads(amount=thread_limit)
    results = []
    thread_errors = []

    for thread in threads:
        if time.monotonic() - start_time > 85:
            break

        if thread.is_group and not include_groups:
            continue

        title = thread.thread_title
        if not title and thread.users:
            title = ", ".join(u.username for u in thread.users)
        if not title:
            title = "不明なユーザー"

        try:
            messages = cl.direct_messages(thread.id, amount=msg_limit)
        except PleaseWaitFewMinutes:
            raise
        except Exception as thread_err:
            err_msg = "{}: {}".format(type(thread_err).__name__, str(thread_err)[:120])
            print("[SKIP] {} -> {}".format(title, err_msg), flush=True)
            thread_errors.append(err_msg)
            continue

        seen_ids = set()
        oldest_ts = None
        cat_counts = Counter()
        sent_by_me = 0
        sent_by_other = 0

        for msg in messages:
            msg_key = getattr(msg, "id", None) or "{}-{}-{}".format(msg.user_id, msg.timestamp, msg.text)
            if msg_key in seen_ids:
                continue
            seen_ids.add(msg_key)

            ts = getattr(msg, "timestamp", None)
            if ts is not None and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts is not None and (oldest_ts is None or ts < oldest_ts):
                oldest_ts = ts

            if cutoff is not None and (ts is None or ts < cutoff):
                continue

            category = classify_message(msg)
            if category is None:
                continue

            cat_counts[category] += 1
            if str(msg.user_id) == my_id:
                sent_by_me += 1
            else:
                sent_by_other += 1

        total = sent_by_me + sent_by_other
        if total == 0:
            continue

        reached_raw_limit = len(messages) >= msg_limit and len(seen_ids) >= msg_limit
        hit_limit = reached_raw_limit and (
            cutoff is None or (oldest_ts is not None and oldest_ts >= cutoff)
        )

        results.append({
            "name": title,
            "is_group": thread.is_group,
            "total": total,
            "hit_limit": hit_limit,
            "me": sent_by_me,
            "other": sent_by_other,
            "my_pct": round((sent_by_me / total) * 100),
            "other_pct": round((sent_by_other / total) * 100),
            "text_count": cat_counts["text"],
            "video_count": cat_counts["video"],
            "call_count": cat_counts["call"],
        })

    if not results and thread_errors:
        raise RuntimeError(thread_errors[0])

    results.sort(key=lambda x: x["total"], reverse=True)
    return results


@app.route("/", methods=["GET", "POST"])
def index():
    ranking = None
    error = None
    need_2fa = False
    is_demo = False
    username = ""
    include_groups = False
    period = "1m"

    if request.method == "POST":
        action = request.form.get("action", "login")
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        verification_code = request.form.get("verification_code", "").strip()
        include_groups = request.form.get("include_groups") == "on"
        period = request.form.get("period", "1m")
        if period not in PERIOD_CONFIG:
            period = "1m"

        if action == "demo":
            is_demo = True
            ranking = build_demo_ranking(period=period, include_groups=include_groups)
        elif not username or not password:
            error = "ユーザーネームとパスワードを入力してください。"
        else:
            try:
                ranking = fetch_dm_ranking(
                    username=username,
                    password=password,
                    period=period,
                    verification_code=verification_code,
                    include_groups=include_groups,
                )
            except TwoFactorRequired:
                need_2fa = True
                error = "2段階認証が有効です。認証アプリまたはSMSの6桁コードを入力して再実行してください。"
            except BadPassword:
                error = "ユーザーネームまたはパスワードが正しくありません。"
            except ChallengeRequired:
                error = "Instagram側で本人確認メールが送信されました。メール認証コードではWEBから突破できないため、公式アプリで「自分です」を承認して数時間おいてください（クラウドサーバーIPでは制限されやすいため、下のデモモードもお試しください）。"
            except PleaseWaitFewMinutes:
                error = "アクセスが集中して一時制限がかかっています。数時間おいてから試してください。"
            except ClientNeedsUpgradeError:
                error = "Instagram側でログイン制限（バージョン判定）がかかっています。海外サーバーIPからのアクセスや連続ログイン時はブロックされるため、下のデモモードで動作をご確認ください。"
            except LoginRequired:
                error = "ログインに失敗しました。公式アプリでセキュリティ確認を行ってから再試行してください。"
            except Exception as e:
                detail = str(e).strip()
                if detail:
                    error = "取得中にエラーが発生しました: {} ({})".format(type(e).__name__, detail[:120])
                else:
                    error = "取得中にエラーが発生しました: {}".format(type(e).__name__)

    return render_template(
        "index.html",
        ranking=ranking,
        error=error,
        need_2fa=need_2fa,
        is_demo=is_demo,
        username=username,
        include_groups=include_groups,
        period=period,
        period_label=PERIOD_CONFIG[period]["label"],
    )


if __name__ == "__main__":
    app.run(debug=True)