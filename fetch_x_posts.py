import argparse
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from openai import OpenAI

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
STATE_FILE = BASE_DIR / "x_state.json"

# ===== X API v2 設定（コスト厳格制限） =====
X_SEARCH_ENDPOINT = "https://api.x.com/2/tweets/search/recent"
MAX_RESULTS_PER_RUN = 30          # 1日あたりの取得上限（X API仕様上 10〜100）
MIN_X_MAX_RESULTS = 10            # X API仕様の最小値
MONTHLY_READ_LIMIT = 1000         # 月間読み取り上限（$0.005 × 1,000 = $5.00）
SINCE_ID_MAX_AGE_DAYS = 6         # Recent Search の7日制限に対する安全マージン
DEFAULT_LOOKBACK_HOURS = 24       # since_id 未使用時の遡及時間

# PC版黒い砂漠の攻略・検証・ポジティブな感想を事前絞り込み（512文字以内）
X_SEARCH_QUERY = (
    '("黒い砂漠" OR "#黒い砂漠") '
    "(攻略 OR 検証 OR 効率 OR おすすめ OR 最高 OR 楽しい OR 神アプデ OR ありがとう) "
    "-is:retweet -is:reply -モバイル -黒い砂漠モバイル -PS4 -PS5 -Xbox -コンソール lang:ja"
)

# ===== AI・既存データ保護設定 =====
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6-luna")
PROTECTED_SOURCES = {"manual"}
DEFAULT_X_CATEGORY = "X反応"

AI_FILTER_SYSTEM_PROMPT = """あなたはMMORPG「黒い砂漠（PC版）」の観測アーカイブ「星紡の天文台」の編集担当です。
渡されたX（旧Twitter）のポスト一覧から、アーカイブに残す価値があるものだけを選別し、指定のJSON形式のみで出力してください。

【採用基準（以下のどちらかに該当するもののみ採用）】
1. 攻略・検証系: PC版黒い砂漠の具体的な攻略情報、検証データ、狩場・金策・生活・航海・装備のコツ、アップデート内容の有益な解説（tags に "攻略" を含める）。
2. ポジティブ反応系: PC版黒い砂漠に対する純粋にポジティブな感想、楽しいプレイ体験、アップデートや新機能への好意的な反応（tags に "感想" を含める）。

【除外基準（該当したら必ず不採用）】
- 黒い砂漠モバイル（BDM）やコンソール版（PS4/PS5/Xbox）に関する投稿
- 愚痴、皮肉、運営批判、他プレイヤーへの煽り・不満
- 中身のない挨拶、単語のみのつぶやき、文脈が分からない雑談、宣伝・スパム・RMT
- 黒い砂漠以外の話題（別ゲームや一般用語の誤爆）

【出力JSONスキーマ】
{
  "selected": [
    {
      "post_id": "元のpost_idをそのまま完全一致で出力",
      "title": "内容が一目で分かる簡潔な日本語タイトル（40文字以内）",
      "summary": "要点の簡潔な日本語要約（1〜3行。元ポストに書かれた事実のみ記述し推測しない）",
      "tags": ["攻略 または 感想", "内容を表す日本語タグを2〜3個（先頭に # は付けない）"]
    }
  ]
}

※採用対象が0件の場合は {"selected": []} を返してください。
※出力は純粋なJSONオブジェクトのみとし、説明文やコードブロック記法は含めないでください。
"""


def is_protected_record(record: dict) -> bool:
    """手動追記など、自動処理から保護すべきレコードかどうかを判定する。"""
    return str(record.get("source") or "").strip().lower() in PROTECTED_SOURCES


def atomic_write_json(path: Path, data: object) -> None:
    """途中中断でもファイルが破損しないよう一時ファイル経由で保存する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def load_state() -> dict:
    """since_id と月間読み取り件数の状態を読み込む（月替わり時は自動リセット）。"""
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    default_state = {
        "month": current_month,
        "monthly_read_count": 0,
        "since_id": None,
        "since_id_updated_at": None,
        "last_run_at": None,
    }
    if not STATE_FILE.exists():
        return default_state

    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return default_state
    except Exception:
        return default_state

    # UTCの月が切り替わったら月間カウンターをリセット
    if state.get("month") != current_month:
        state["month"] = current_month
        state["monthly_read_count"] = 0

    for k, v in default_state.items():
        state.setdefault(k, v)
    return state


def can_use_since_id(state: dict, now_utc: datetime) -> bool:
    """since_id が存在し、かつ Recent Search の7日制限内（6日以内）か判定する。"""
    since_id = state.get("since_id")
    updated_at_raw = state.get("since_id_updated_at")
    if not since_id or not updated_at_raw:
        return False
    try:
        updated_dt = datetime.fromisoformat(updated_at_raw.replace("Z", "+00:00"))
        return (now_utc - updated_dt) < timedelta(days=SINCE_ID_MAX_AGE_DAYS)
    except Exception:
        return False


def fetch_recent_x_posts(bearer_token: str, state: dict) -> tuple[list[dict], str | None] | None:
    """
    X API v2 Recent Search を1回だけ呼び出す。
    ユーザー読み取り課金（$0.010/件）を防ぐため expansions / user.fields は絶対に含めない。
    エラー時はリトライせず None を返して安全終了する。
    """
    used = int(state.get("monthly_read_count") or 0)
    remaining = MONTHLY_READ_LIMIT - used
    if remaining < MIN_X_MAX_RESULTS:
        print(
            f"[上限到達] 今月({state['month']})の読み取り件数が {used}/{MONTHLY_READ_LIMIT} 件に達したため、"
            "APIリクエストをスキップします。"
        )
        return None

    fetch_limit = max(MIN_X_MAX_RESULTS, min(MAX_RESULTS_PER_RUN, remaining))
    now_utc = datetime.now(timezone.utc)

    # ※expansions や user.fields、author_id は意図的に一切指定しない
    params: dict[str, str | int] = {
        "query": X_SEARCH_QUERY,
        "max_results": fetch_limit,
        "tweet.fields": "created_at,public_metrics,lang",
        "sort_order": "recency",
    }

    if can_use_since_id(state, now_utc):
        params["since_id"] = str(state["since_id"])
        print(f"X API 検索開始: since_id={params['since_id']} / max_results={fetch_limit}")
    else:
        start_dt = now_utc - timedelta(hours=DEFAULT_LOOKBACK_HOURS)
        params["start_time"] = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"X API 検索開始: start_time={params['start_time']} / max_results={fetch_limit}")

    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "User-Agent": "HoshitsumugiObservatory/1.0",
    }

    try:
        resp = requests.get(X_SEARCH_ENDPOINT, headers=headers, params=params, timeout=20)
    except requests.RequestException as e:
        print(f"[通信エラー] リトライせず安全終了します: {e}")
        return None

    # 401/402/403/429 を含む非200応答はリトライせず即座に安全終了
    if resp.status_code in (401, 402, 403, 429):
        print(
            f"[安全中断] X API が HTTP {resp.status_code} を返しました（認証・残高・レート制限等）。"
            f"リトライせず終了します。詳細: {resp.text[:300]}"
        )
        return None
    if resp.status_code != 200:
        print(f"[安全中断] X API エラー HTTP {resp.status_code}: {resp.text[:300]}")
        return None

    payload = resp.json()
    posts = payload.get("data") or []
    meta = payload.get("meta") or {}
    newest_id = meta.get("newest_id")

    if not newest_id and posts:
        newest_id = str(max(int(p["id"]) for p in posts if str(p.get("id", "")).isdigit()))

    return posts, newest_id


def filter_and_format_posts_with_ai(posts: list[dict], openai_api_key: str) -> list[dict]:
    """取得した最大30件のポストをまとめてAIへ渡し、選別＆要約JSONを取得する。"""
    if not posts:
        return []

    client = OpenAI(api_key=openai_api_key)
    compact_input = []
    for p in posts:
        metrics = p.get("public_metrics") or {}
        compact_input.append(
            {
                "post_id": str(p.get("id") or ""),
                "created_at": p.get("created_at") or "",
                "like_count": metrics.get("like_count", 0),
                "text": str(p.get("text") or "").strip(),
            }
        )

    user_message = (
        f"以下の {len(compact_input)} 件のXポストを精査し、採用基準を満たすものだけJSONで返してください。\n\n"
        + json.dumps(compact_input, ensure_ascii=False, indent=2)
    )

    try:
        try:
            resp = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {"role": "system", "content": AI_FILTER_SYSTEM_PROMPT},
                    {"role": "user", "content": user_message},
                ],
                response_format={"type": "json_object"},
                reasoning_effort="low",
            )
        except Exception:
            resp = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {"role": "system", "content": AI_FILTER_SYSTEM_PROMPT},
                    {"role": "user", "content": user_message},
                ],
                response_format={"type": "json_object"},
            )

        raw = (resp.choices[0].message.content or "").strip()
        parsed = json.loads(raw)
        selected = parsed.get("selected")
        return selected if isinstance(selected, list) else []
    except Exception as e:
        print(f"[AI選別エラー] {e}")
        return []


def build_observatory_record(ai_item: dict, raw_post: dict) -> dict:
    """選別済みポストを星紡の天文台 data.json スキーマへ変換する。"""
    post_id = str(raw_post["id"])
    post_url = f"https://x.com/i/web/status/{post_id}"
    category = DEFAULT_X_CATEGORY

    category = str(ai_item.get("category") or "").strip()
    if category not in ALLOWED_CATEGORIES:
        category = "所感・観測メモ"

    title = str(ai_item.get("title") or "").strip() or "X観測メモ（黒い砂漠）"
    summary = str(ai_item.get("summary") or "").strip()
    raw_text = str(raw_post.get("text") or "").strip()

    content_lines = []
    if summary:
        content_lines.append(summary)
    if raw_text:
        content_lines.append(f"--- 原文 ---\n{raw_text}")
    content_lines.append(f"元ポスト: {post_url}")
    content = "\n\n".join(content_lines)

    raw_tags = ai_item.get("tags") or []
    tags = []
    for t in ["X観測", "黒い砂漠", *[str(x) for x in raw_tags]]:
        cleaned = t.lstrip("#").strip()
        if cleaned:
            tag_val = f"#{cleaned}"
            if tag_val not in tags:
                tags.append(tag_val)

    timestamp = str(raw_post.get("created_at") or datetime.now(timezone.utc).isoformat())

    # 既存スクリプトとの衝突防止:
    # - source="x_api" -> fetch_discord.py の非表示化対象外
    # - urls=[] / meta.ai_processed=True -> enrich_urls.py の再処理対象外
    # - quotes=[] -> fetch_costume_images.py の画像取得対象外
    return {
        "id": f"x_{post_id}",
        "source": "x_api",
        "category": category,
        "title": title,
        "author": "X観測（自動収集）",
        "timestamp": timestamp,
        "updated_at": None,
        "source_url": post_url,
        "tags": tags,
        "urls": [],
        "reactions": [],
        "content": content,
        "images": [],
        "sections": [],
        "meta": {
            "ai_processed": True,
            "ai_model": OPENAI_MODEL,
            "x_post_id": post_id,
        },
        "quotes": [],
        "hidden": False,
    }


def main():
    parser = argparse.ArgumentParser(description="X API v2 から黒い砂漠（PC版）の攻略・好意反応を収集")
    parser.add_argument("--dry-run", action="store_true", help="data.json への書き込みをスキップして確認のみ行う")
    args = parser.parse_args()

    bearer_token = os.environ.get("X_BEARER_TOKEN", "").strip()
    openai_api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not bearer_token:
        print("⚠ 環境変数 X_BEARER_TOKEN が未設定のため終了します。")
        return
    if not openai_api_key:
        print("⚠ 環境変数 OPENAI_API_KEY が未設定のため終了します。")
        return

    state = load_state()
    result = fetch_recent_x_posts(bearer_token, state)
    if result is None:
        return

    posts, newest_id = result
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 課金が発生した読み取り件数と since_id は AI 処理前に即座に確定保存（重複取得・再課金防止）
    read_count = len(posts)
    state["monthly_read_count"] = int(state.get("monthly_read_count") or 0) + read_count
    state["last_run_at"] = now_iso
    if newest_id:
        state["since_id"] = str(newest_id)
        state["since_id_updated_at"] = now_iso

    atomic_write_json(STATE_FILE, state)
    print(
        f"X API 取得完了: {read_count} 件 "
        f"（今月累計: {state['monthly_read_count']}/{MONTHLY_READ_LIMIT} 件 / since_id={state['since_id']}）"
    )

    if not posts:
        print("新規ポストはありませんでした。")
        return

    post_map = {str(p["id"]): p for p in posts if p.get("id")}
    selected_items = filter_and_format_posts_with_ai(posts, openai_api_key)
    print(f"AI選別結果: {len(selected_items)} / {read_count} 件を採用")

    if not selected_items:
        return

    if DATA_FILE.exists():
        records = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    else:
        records = []

    existing_ids = {str(r.get("id") or "").strip() for r in records if r.get("id")}
    existing_source_urls = {str(r.get("source_url") or "").strip() for r in records if r.get("source_url")}
    protected_ids = {
        str(r.get("id") or "").strip()
        for r in records
        if is_protected_record(r) and r.get("id")
    }

    added_records = []
    for ai_item in selected_items:
        pid = str(ai_item.get("post_id") or "").strip()
        raw_post = post_map.get(pid)
        if not raw_post:
            continue

        rec_id = f"x_{pid}"
        post_url = f"https://x.com/i/web/status/{pid}"
        if rec_id in protected_ids or rec_id in existing_ids or post_url in existing_source_urls:
            continue

        new_rec = build_observatory_record(ai_item, raw_post)
        added_records.append(new_rec)
        existing_ids.add(rec_id)
        existing_source_urls.add(post_url)

    if not added_records:
        print("追加対象の新規レコードはありませんでした（すべて登録済み）。")
        return

    if args.dry_run:
        print("[DRY-RUN] 追加予定レコード:")
        print(json.dumps(added_records, ensure_ascii=False, indent=2))
        return

    # 既存レコード（manual含む）は一切変更せず追記し、timestamp 降順でアトミック保存
    merged = added_records + records
    merged.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    atomic_write_json(DATA_FILE, merged)
    print(f"完了: {len(added_records)} 件のX観測レコードを data.json に追加しました。")


if __name__ == "__main__":
    main()
