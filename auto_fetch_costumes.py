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

# 黒い砂漠 公式サイト お知らせ一覧（_categoryNo=5: パール商店 / _categoryNo=0: 全体）
NOTICE_LIST_URLS = [
    "https://blackdesert.pearlabyss.com/JP/ja-JP/News/Notice?_categoryNo=5",
    "https://blackdesert.pearlabyss.com/JP/ja-JP/News/Notice?_categoryNo=0",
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
TITLE_EXCLUDE_PATTERN = re.compile(r"スクリーンショットイベント|当選者|\[GMノート\]|命名コメント")
SKIP_IMG_PATTERN = re.compile(
    r"(logo|icon|btn|button|sns|facebook|twitter|youtube|discord|banner_common|footer|header|spacer|blank)",
    re.IGNORECASE,
)

JST = timezone(timedelta(hours=9))

PROTECTED_SOURCES = {"manual"}

def is_protected_record(record: dict) -> bool:
    """手動追記など、自動処理から保護すべきレコードかどうかを判定する。"""
    return str(record.get("source") or "").strip().lower() in PROTECTED_SOURCES

def extract_board_no(url: str) -> str:
    """URLから記事固有の _boardNo（または boardNo）を抽出する"""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for key in ("_boardNo", "boardNo"):
        if key in qs and qs[key]:
            return qs[key][0]
    m = re.search(r"_?boardNo=(\d+)", url, re.IGNORECASE)
    return m.group(1) if m else url


def collect_existing_ids(records: list[dict]) -> set[str]:
    """data.json 内にすでに登録されている記事の id / _boardNo / URL を収集"""
    existing = set()
    for rec in records:
        rec_id = str(rec.get("id") or "").strip()
        if rec_id:
            existing.add(rec_id)
            if rec_id.startswith("costume_"):
                existing.add(rec_id.replace("costume_", "", 1))
        for u in rec.get("urls") or []:
            u_str = str(u or "").strip()
            if u_str:
                existing.add(u_str)
                existing.add(extract_board_no(u_str))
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
    """公式サイトのお知らせ一覧（_categoryNo=5）から [新衣装] 記事のタイトルとURLを収集する"""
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
            href_lower = href.lower()
            if "notice/detail" not in href_lower or "boardno=" not in href_lower:
                continue

            title_text = " ".join(a.get_text(" ", strip=True).split())
            if not title_text or not TITLE_TARGET_PATTERN.search(title_text):
                continue
            if TITLE_EXCLUDE_PATTERN.search(title_text):
                continue

            full_url = urljoin(list_url, href)
            board_no = extract_board_no(full_url)
            if board_no in seen_boards:
                continue

            seen_boards.add(board_no)
            found.append({"title": title_text, "url": full_url, "board_no": board_no})

        print(f"[一覧確認] {list_url} -> {len(found)} 件の [新衣装] 記事を検出")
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
    period_match = re.search(
        r"(販売期間|販売日程|発売予定日)[：:\s]*([^\n]+(?:\n[^\n]*\d{4}年[^\n]+)?)",
        full_text,
    )
    if period_match:
        period_val = " ".join(period_match.group(2).split())
        notes.append(f"・販売期間：{period_val[:90]}")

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


def extract_costume_image_urls(soup: BeautifulSoup, page_url: str) -> list[str]:
    """記事内の着用見本画像URLを重複なく抽出する（pearlcdnの高画質画像を優先）"""
    container = (
        soup.select_one(".view_detail, .board_view, .news_view, .article_content, article")
        or soup.body
    )
    if not container:
        return []

    pearlcdn_urls = []
    fallback_urls = []
    seen_keys = set()

    def register(raw_url: str, target_list: list[str]):
        if not raw_url or raw_url.startswith("data:") or SKIP_IMG_PATTERN.search(raw_url):
            return
        full_url = urljoin(page_url, raw_url)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            return
        # 同じファイル名の重複（拡大リンクとサムネイルの二重取得）を防止
        dedup_key = Path(parsed.path).name.lower() or full_url
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        target_list.append(full_url)

    # 1. 拡大リンク(<a href>)と<img>から pearlcdn のニュース画像を優先抽出
    for a in container.find_all("a", href=True):
        href = a["href"].strip()
        if "pearlcdn.com" in href and "/upload/news/" in href.lower():
            register(href, pearlcdn_urls)

    for img in container.find_all("img"):
        raw_src = (
            img.get("data-original")
            or img.get("data-src")
            or img.get("src")
            or ""
        ).strip()
        if "pearlcdn.com" in raw_src and "/upload/news/" in raw_src.lower():
            register(raw_src, pearlcdn_urls)
        else:
            register(raw_src, fallback_urls)

    return pearlcdn_urls if pearlcdn_urls else fallback_urls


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
        soup.select_one(".view_detail, .board_view, .news_view, .article_content, article")
        or soup.body
    )
    if not body:
        return None

    title_el = soup.select_one(".view_title, .board_title, h1, h2")
    title = " ".join(title_el.get_text(" ", strip=True).split()) if title_el else article["title"]
    if not TITLE_TARGET_PATTERN.search(title):
        title = article["title"]

    summary_text, excerpt_text = parse_costume_summary(body)
    candidate_urls = extract_costume_image_urls(soup, url)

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
                "images": [],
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
    protected_ids = {
        str(rec.get("id") or "").strip()
        for rec in records
        if is_protected_record(rec) and rec.get("id")
    }
    candidates = fetch_new_costume_links()

    if not candidates:
        print("現在、一覧から [新衣装] 記事が見つかりませんでした。")
        return

    new_records = []
    for item in candidates:
        candidate_id = f"costume_{item['board_no']}"
        if (
            candidate_id in protected_ids
            or candidate_id in existing_ids
            or item["url"] in existing_ids
            or item["board_no"] in existing_ids
        ):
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
