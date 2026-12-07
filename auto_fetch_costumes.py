import hashlib
import io
import json
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
COSTUME_IMG_DIR = BASE_DIR / "images" / "costumes"

# 黒い砂漠 公式サイト お知らせ一覧（boardType=4: パール商店 / boardType=0: 全体）
NOTICE_LIST_URLS = [
    "https://www.jp.playblackdesert.com/ja-JP/News/Notice?boardType=4",
    "https://www.jp.playblackdesert.com/ja-JP/News/Notice?boardType=0",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

MIN_WIDTH = 320
MIN_HEIGHT = 320
MAX_DIMENSION = 1280
MAX_IMAGES_PER_ARTICLE = 15

TITLE_TARGET_PATTERN = re.compile(r"\[新衣装\]|新衣装")
SKIP_IMG_PATTERN = re.compile(
    r"(logo|icon|btn|button|sns|facebook|twitter|youtube|discord|banner_common|footer|header|spacer|blank)",
    re.IGNORECASE,
)

JST = timezone(timedelta(hours=9))


def extract_board_no(url: str) -> str:
    """URLから記事固有の boardNo を抽出する"""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if "boardNo" in qs and qs["boardNo"]:
        return qs["boardNo"][0]
    m = re.search(r"boardNo=(\d+)", url)
    return m.group(1) if m else url


def collect_existing_ids(records: list[dict]) -> set[str]:
    """data.json 内にすでに登録されている記事の boardNo / URL を収集"""
    existing = set()
    for rec in records:
        for q in rec.get("quotes") or []:
            u = (q.get("url") or "").strip()
            if u:
                existing.add(u)
                existing.add(extract_board_no(u))
        for m in re.findall(r"https?://[^\s]+", rec.get("content") or ""):
            existing.add(m)
            existing.add(extract_board_no(m))
    return existing


def fetch_new_costume_links() -> list[dict]:
    """公式サイトのお知らせ一覧から [新衣装] 記事のタイトルとURLを収集する"""
    found = []
    seen_boards = set()

    for list_url in NOTICE_LIST_URLS:
        try:
            resp = requests.get(list_url, headers=HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as e:
            print(f"[一覧取得スキップ] {list_url}: {e}")
            continue

        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if "Notice/Detail" not in href and "boardNo=" not in href:
                continue

            title_text = " ".join(a.get_text(" ", strip=True).split())
            if not title_text or not TITLE_TARGET_PATTERN.search(title_text):
                continue

            full_url = urljoin(list_url, href)
            board_no = extract_board_no(full_url)
            if board_no in seen_boards:
                continue

            seen_boards.add(board_no)
            found.append({"title": title_text, "url": full_url, "board_no": board_no})

        if found:
            break

    return found


def parse_costume_summary(body_soup: BeautifulSoup) -> tuple[str, str]:
    """記事本文から販売期間・対象クラス等のコーデ参考メモと引用抜粋を抽出する"""
    lines = [
        " ".join(line.split())
        for line in body_soup.get_text("\n").splitlines()
        if line.strip()
    ]
    full_text = "\n".join(lines)

    notes = []
    # 販売期間の抽出
    period_match = re.search(
        r"(販売期間|販売日程)[：:\s]*([^\n]+(?:\n[^\n]*\d{4}年[^\n]+)?)",
        full_text,
    )
    if period_match:
        period_val = " ".join(period_match.group(2).split())
        notes.append(f"・販売期間：{period_val[:90]}")

    # 対象クラスの抽出
    class_match = re.search(
        r"(対象クラス|着用可能クラス|発売クラス)[：:\s]*([^\n]+)",
        full_text,
    )
    if class_match:
        notes.append(f"・対象クラス：{class_match.group(2)[:90]}")
    elif "全クラス" in full_text:
        notes.append("・対象クラス：全クラス着用可能")

    if not notes:
        notes.append("・公式サイトで公開された新衣装・アバターの紹介記事です。")

    summary_text = "\n".join(notes) + "\n#パール商店 #新衣装"
    excerpt_text = "\n".join(lines[:6])[:260]
    return summary_text, excerpt_text


def download_and_format_image(img_url: str, save_stem: str) -> str | None:
    """着用見本画像をダウンロードし、UIアイコン除外・リサイズ・WebP化して保存"""
    try:
        resp = requests.get(img_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        img = Image.open(io.BytesIO(resp.content))

        w, h = img.size
        if w < MIN_WIDTH or h < MIN_HEIGHT:
            return None

        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img = img.convert("RGBA")
        else:
            img = img.convert("RGB")

        if max(w, h) > MAX_DIMENSION:
            img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)

        COSTUME_IMG_DIR.mkdir(parents=True, exist_ok=True)
        out_path = COSTUME_IMG_DIR / f"{save_stem}.webp"
        img.save(out_path, format="WEBP", quality=86, method=4)
        return f"images/costumes/{out_path.name}"
    except Exception as e:
        print(f"  [画像スキップ] {img_url}: {e}")
        return None


def scrape_costume_article(article: dict) -> dict | None:
    """[新衣装] 紹介ページの詳細テキストと着用見本画像を取得し、data.json用レコードを生成"""
    url = article["url"]
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        print(f"[詳細取得失敗] {url}: {e}")
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    body = (
        soup.select_one(".view_detail")
        or soup.select_one(".board_view")
        or soup.select_one(".news_view")
        or soup.select_one("article")
        or soup.body
    )
    if not body:
        return None

    # 記事タイトルの取得（一覧より正確なタイトルがあれば上書き）
    title_el = soup.select_one(".view_title, .board_title, h1, h2")
    title = " ".join(title_el.get_text(" ", strip=True).split()) if title_el else article["title"]
    if not TITLE_TARGET_PATTERN.search(title):
        title = article["title"]

    summary_text, excerpt_text = parse_costume_summary(body)

    # 本文内の画像URLを抽出
    candidate_urls = []
    seen_urls = set()
    for img in body.find_all("img"):
        raw_src = (
            img.get("data-original")
            or img.get("data-src")
            or img.get("src")
            or ""
        ).strip()
        if not raw_src or raw_src.startswith("data:") or SKIP_IMG_PATTERN.search(raw_src):
            continue
        full_img_url = urljoin(url, raw_src)
        if urlparse(full_img_url).scheme in ("http", "https") and full_img_url not in seen_urls:
            seen_urls.add(full_img_url)
            candidate_urls.append(full_img_url)

    board_hash = hashlib.sha1(article["board_no"].encode("utf-8")).hexdigest()[:10]
    saved_images = []
    for idx, img_url in enumerate(candidate_urls, start=1):
        if len(saved_images) >= MAX_IMAGES_PER_ARTICLE:
            break
        rel_path = download_and_format_image(img_url, f"costume_{board_hash}_{idx:02d}")
        if rel_path:
            saved_images.append(rel_path)

    now_iso = datetime.now(JST).isoformat(timespec="seconds")
    return {
        "id": f"costume_{article['board_no']}",
        "category": "パール商店",
        "title": title,
        "author": "自動観測システム",
        "timestamp": now_iso,
        "tags": ["#パール商店", "#新衣装", "#アバター"],
        "content": summary_text,
        "quotes": [
            {
                "title": title,
                "excerpt": excerpt_text,
                "url": url,
                "images": [],  # ギャラリー重複防止のため本体 images 側に集約
            }
        ],
        "images": saved_images,
        "hidden": False,
    }


def main():
    records = []
    if DATA_FILE.exists():
        records = json.loads(DATA_FILE.read_text(encoding="utf-8"))

    existing_ids = collect_existing_ids(records)
    candidates = fetch_new_costume_links()

    if not candidates:
        print("現在、一覧から [新衣装] 記事が見つかりませんでした。")
        return

    new_records = []
    for item in candidates:
        if item["url"] in existing_ids or item["board_no"] in existing_ids:
            continue
        print(f"新規 [新衣装] 記事を取得中: {item['title']}")
        rec = scrape_costume_article(item)
        if rec:
            new_records.append(rec)
            print(f"  -> 登録完了（着用見本画像: {len(rec['images'])}枚）")
        time.sleep(1.0)

    if new_records:
        updated = new_records + records
        DATA_FILE.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n完了: {len(new_records)} 件の新衣装カタログを data.json に追加しました。")
    else:
        print("\n新規の [新衣装] 記事はありませんでした（すべて登録済み）。")


if __name__ == "__main__":
    main()
