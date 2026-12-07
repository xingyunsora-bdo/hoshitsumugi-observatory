import hashlib
import io
import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"
COSTUME_IMG_DIR = BASE_DIR / "images" / "costumes"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
}

# 着用見本とみなす最小サイズ（UIアイコン・装飾線を除外）
MIN_WIDTH = 320
MIN_HEIGHT = 320
# Web表示用の最大長辺（ファイル肥大化を防止）
MAX_DIMENSION = 1280
# 1記事あたりの保存上限枚数
MAX_IMAGES_PER_ARTICLE = 12

COSTUME_PATTERN = re.compile(r"\[新衣装\]|新衣装|衣装箱|衣装セット|アバター|パール商店")
SKIP_URL_PATTERN = re.compile(
    r"(logo|icon|btn|button|sns|facebook|twitter|youtube|discord|banner_common|footer|header|spacer|blank)",
    re.IGNORECASE,
)


def is_costume_target(record: dict, quote: dict | None = None) -> bool:
    """新衣装・パール商店の引用記事かどうかを判定"""
    if record.get("category") in ("公式アップデート", "活動ログ・時給"):
        tags = " ".join(record.get("tags") or [])
        if "パール商店" not in tags:
            return False

    parts = [
        record.get("title", ""),
        record.get("content", ""),
        " ".join(record.get("tags") or []),
    ]
    if quote:
        parts.extend([quote.get("title", ""), quote.get("excerpt", "")])
    return bool(COSTUME_PATTERN.search(" ".join(parts)))


def extract_article_image_urls(page_url: str) -> list[str]:
    """記事本文から着用見本候補の画像URLを抽出する"""
    resp = requests.get(page_url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # 黒い砂漠公式サイト・一般的なニュース記事の本文コンテナを優先探索
    body = (
        soup.select_one(".view_detail")
        or soup.select_one(".board_view")
        or soup.select_one(".news_view")
        or soup.select_one("article")
        or soup.body
    )
    if not body:
        return []

    urls = []
    seen = set()
    for img in body.find_all("img"):
        raw_src = (
            img.get("data-original")
            or img.get("data-src")
            or img.get("src")
            or ""
        ).strip()
        if not raw_src or raw_src.startswith("data:"):
            continue
        if SKIP_URL_PATTERN.search(raw_src):
            continue

        full_url = urljoin(page_url, raw_src)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if full_url not in seen:
            seen.add(full_url)
            urls.append(full_url)

    return urls


def download_and_format_image(img_url: str, save_stem: str) -> str | None:
    """画像をダウンロードし、サイズ選別・リサイズ・WebP整形して相対パスを返す"""
    try:
        resp = requests.get(img_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        img = Image.open(io.BytesIO(resp.content))

        w, h = img.size
        if w < MIN_WIDTH or h < MIN_HEIGHT:
            return None

        # 透過がある場合はRGBA、それ以外はRGBに変換
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img = img.convert("RGBA")
        else:
            img = img.convert("RGB")

        # 縦横比を保ったまま最大長辺を MAX_DIMENSION に収める
        if max(w, h) > MAX_DIMENSION:
            img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)

        COSTUME_IMG_DIR.mkdir(parents=True, exist_ok=True)
        out_path = COSTUME_IMG_DIR / f"{save_stem}.webp"
        img.save(out_path, format="WEBP", quality=86, method=4)

        return f"images/costumes/{out_path.name}"
    except Exception as e:
        print(f"  [スキップ] {img_url} ({e})")
        return None


def enrich_costume_images_in_record(record: dict) -> bool:
    """1件のレコード内の引用URLから未取得の着用見本画像を取得して保存する"""
    quotes = record.get("quotes")
    if not isinstance(quotes, list) or not quotes:
        return False

    updated = False
    rec_images = list(record.get("images") or [])

    for q_idx, quote in enumerate(quotes):
        url = (quote.get("url") or "").strip()
        if not url:
            continue
        # すでに引用画像が保存済みならスキップ
        if quote.get("images"):
            continue
        if not is_costume_target(record, quote):
            continue

        print(f"着用見本画像を取得中: {quote.get('title') or url}")
        try:
            candidate_urls = extract_article_image_urls(url)
        except Exception as e:
            print(f"  [ページ取得失敗] {url}: {e}")
            continue

        url_hash = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
        saved_paths = []

        for img_url in candidate_urls:
            if len(saved_paths) >= MAX_IMAGES_PER_ARTICLE:
                break
            stem = f"{url_hash}_{q_idx}_{len(saved_paths) + 1:02d}"
            rel_path = download_and_format_image(img_url, stem)
            if rel_path:
                saved_paths.append(rel_path)

        if saved_paths:
            quote["images"] = saved_paths
            for p in saved_paths:
                if p not in rec_images:
                    rec_images.append(p)
            updated = True
            print(f"  -> {len(saved_paths)} 枚の着用見本を保存しました")

    if updated:
        record["images"] = rec_images
    return updated


def main():
    if not DATA_FILE.exists():
        print(f"{DATA_FILE} が見つかりません。")
        return

    records = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    changed_count = 0

    for rec in records:
        if rec.get("hidden"):
            continue
        if enrich_costume_images_in_record(rec):
            changed_count += 1

    if changed_count > 0:
        DATA_FILE.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n完了: {changed_count} 件のレコードに着用見本画像を追加しました。")
    else:
        print("\n新規に追加する着用見本画像はありませんでした。")


if __name__ == "__main__":
    main()
