import os
import json
import requests
from pathlib import Path

# === 設定：手順2で控えたチャンネルIDに書き換えてください ===
CHANNELS = {
    "有益情報・資料": "1578260077360717894",
    "所感・観測メモ": "1578260149573914694",
    "活動ログ・時給": "1578260233825034280",
}

DATA_FILE = Path("data.json")
IMAGES_DIR = Path("images")
TOKEN = os.environ["DISCORD_BOT_TOKEN"]
HEADERS = {"Authorization": f"Bot {TOKEN}"}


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


def fetch_messages(channel_id, limit=100):
    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    res = requests.get(url, headers=HEADERS, params={"limit": limit}, timeout=30)
    res.raise_for_status()
    return res.json()


def main():
    existing = load_existing_data()
    records_by_id = {item["id"]: item for item in existing}

    for category, channel_id in CHANNELS.items():
        if not channel_id or not channel_id.isdigit():
            print(f"スキップ（ID未設定）: {category}")
            continue

        messages = fetch_messages(channel_id)
        for msg in messages:
            # Bot自身の投稿や中身が空のシステムメッセージは除外
            if msg.get("author", {}).get("bot"):
                continue

            msg_id = msg["id"]
            content = msg.get("content", "").strip()
            attachments = msg.get("attachments", [])

            if not content and not attachments:
                continue

            # 添付画像をリポジトリ内へ保存（Discordリンク切れ対策）
            saved_images = []
            for idx, att in enumerate(attachments):
                if str(att.get("content_type", "")).startswith("image/"):
                    img_path = download_image(att["url"], msg_id, idx, att.get("filename", "img.png"))
                    if img_path:
                        saved_images.append(img_path)

            records_by_id[msg_id] = {
                "id": msg_id,
                "category": category,
                "author": msg.get("author", {}).get("global_name") or msg.get("author", {}).get("username", "unknown"),
                "timestamp": msg["timestamp"],
                "content": content,
                "images": saved_images,
            }

    # 新しい投稿が上に来るように並び替えて保存
    sorted_records = sorted(records_by_id.values(), key=lambda x: x["timestamp"], reverse=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted_records, f, ensure_ascii=False, indent=2)

    print(f"保存完了: 合計 {len(sorted_records)} 件")


if __name__ == "__main__":
    main()
