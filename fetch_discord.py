import os
import re
import json
import requests
from pathlib import Path

# === 設定：手順2で控えたチャンネルIDに書き換えてください ===
CHANNELS = {
    "有益情報・資料": "1578260077360717894",
    "所感・観測メモ": "1578260149573914694",
    "活動ログ・時給": "1578260233825034280",
}

# 任意：Discordの元投稿リンク(source_url)を作りたい場合はサーバーIDを設定
GUILD_ID = ""

DATA_FILE = Path("data.json")
IMAGES_DIR = Path("images")
TOKEN = os.environ["DISCORD_BOT_TOKEN"]
HEADERS = {"Authorization": f"Bot {TOKEN}"}

URL_PATTERN = re.compile(r"https?://[^\s<>]+")
TAG_PATTERN = re.compile(r"(?:^|\s)#([^\s#]+)")
PROTECTED_SOURCES = {"manual"}


def is_protected_record(record: dict) -> bool:
    """手動追記など、自動処理から保護すべきレコードかどうかを判定する。"""
    return str(record.get("source") or "").strip().lower() in PROTECTED_SOURCES

def load_existing_data():
    if DATA_FILE.exists():
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def download_image(url, msg_id, index, filename):
    IMAGES_DIR.mkdir(exist_ok=True)
    ext = Path(filename).suffix or ".png"
    local_name = f"{msg_id}_{index}{ext}"
    local_path = IMAGES_DIR / local_name

    if not local_path.exists():
        res = requests.get(url, timeout=30)
        if res.status_code == 200:
            local_path.write_bytes(res.content)
        else:
            return None
    return f"images/{local_name}"


def fetch_all_messages(channel_id, headers):
    """チャンネル内の全メッセージをページネーションで取得する"""
    all_messages = []
    before = None

    while True:
        params = {"limit": 100}
        if before:
            params["before"] = before

        url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
        res = requests.get(url, headers=headers, params=params, timeout=20)
        res.raise_for_status()
        batch = res.json()

        if not batch:
            break

        all_messages.extend(batch)
        if len(batch) < 100:
            break

        before = batch[-1]["id"]

    return all_messages

def extract_urls(text):
    return list(dict.fromkeys(URL_PATTERN.findall(text or "")))


def extract_tags(text):
    return list(dict.fromkeys(TAG_PATTERN.findall(text or "")))


def extract_reactions(msg):
    reactions = []
    for r in msg.get("reactions", []):
        emoji = r.get("emoji", {})
        name = emoji.get("name")
        if name:
            reactions.append(name)
    return reactions


def main():
    existing = load_existing_data()
    records_by_id = {}
    no_id_records = []
    for item in existing:
        if item.get("id") is not None:
            records_by_id[str(item["id"])] = item
        else:
            no_id_records.append(item)

    # チャンネルごとに「現在Discord上に残っているID」を記録
    active_ids_by_category = {}

    for category, channel_id in CHANNELS.items():
        if not channel_id:
            continue
        try:
            messages = fetch_all_messages(channel_id, HEADERS)
        except Exception as e:
            print(f"取得エラー ({category}): {e} ※既存データを保護します")
            continue

        # 取得に成功したチャンネルだけ、現存IDセットを確定させる
        active_ids_by_category[category] = {str(m["id"]) for m in messages}

        for msg in messages:
            if msg.get("author", {}).get("bot"):
                continue

            msg_id = str(msg["id"])
            prev = records_by_id.get(msg_id, {})

            # 保護対象ソース（manual等）とIDが衝突した場合は上書きせずスキップ
            if prev and is_protected_record(prev):
                continue

            content = msg.get("content", "").strip()
            attachments = msg.get("attachments", [])

            if not content and not attachments:
                continue

            saved_images = []
            for idx, att in enumerate(attachments):
                if str(att.get("content_type", "")).startswith("image/"):
                    img_path = download_image(att["url"], msg_id, idx, att.get("filename", "img.png"))
                    if img_path:
                        saved_images.append(img_path)

            prev_meta = prev.get("meta", {}) if isinstance(prev.get("meta"), dict) else {}

            source_url = (
                f"https://discord.com/channels/{GUILD_ID}/{channel_id}/{msg_id}"
                if GUILD_ID
                else prev.get("source_url", "")
            )

            merged_images = list(dict.fromkeys(saved_images + list(prev.get("images") or [])))

            rec_data = {
                "id": msg_id,
                "source": prev.get("source", "discord"),
                "category": category,
                "title": prev.get("title", ""),
                "author": msg.get("author", {}).get("global_name") or msg.get("author", {}).get("username", "unknown"),
                "timestamp": msg["timestamp"],
                "updated_at": msg.get("edited_timestamp"),
                "source_url": source_url,
                "tags": extract_tags(content),
                "urls": extract_urls(content),
                "reactions": extract_reactions(msg),
                "content": content,
                "images": merged_images,
                "sections": prev.get("sections", []),
                "meta": {
                    "ai_processed": prev_meta.get("ai_processed", False),
                    **prev_meta,
                },
                "quotes": prev.get("quotes", []),
            }
            for key in ("concept", "style_tags", "target_classes", "gimmick"):
                if key in prev:
                    rec_data[key] = prev[key]

            records_by_id[msg_id] = rec_data
            }

    # 削除された投稿は消さずに hidden: True を付与（保護対象レコードは一切変更しない）
    all_records = list(no_id_records)
    for rec in records_by_id.values():
        if is_protected_record(rec):
            all_records.append(rec)
            continue

        cat = rec.get("category", "")
        if rec.get("source") == "discord" and cat in active_ids_by_category:
            if str(rec["id"]) not in active_ids_by_category[cat]:
                if not rec.get("hidden"):
                    print(f"非表示化: [{cat}] {rec['id']}")
                rec["hidden"] = True
            else:
                rec["hidden"] = False
        all_records.append(rec)

    # 新しい順に並び替えて保存
    all_records.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(all_records, f, ensure_ascii=False, indent=2)

    print(f"保存完了: 合計 {len(all_records)} 件")


if __name__ == "__main__":
    main()
