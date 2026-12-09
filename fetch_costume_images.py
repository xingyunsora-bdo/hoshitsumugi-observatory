import argparse
import base64
import hashlib
import io
import json
import os
import re
import tempfile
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

# Vision解析用パラメータ
VISION_MODEL = "gpt-6-luna"
MAX_VISION_IMAGES = 3      # 1衣装あたりAIに渡す代表画像の最大枚数
VISION_MAX_SIDE = 960      # AI送信時の長辺上限（トークン節約）
PROTECTED_SOURCES = {"manual"}


def is_protected_record(record: dict) -> bool:
    """手動追記など、自動処理から保護すべきレコードかどうかを判定する。"""
    return str(record.get("source") or "").strip().lower() in PROTECTED_SOURCES

COSTUME_STRICT_PATTERN = re.compile(r"\x5b新衣装\x5d|新衣装|衣装セット|アバター|武器衣装|メルブのアトリエ")
NON_COSTUME_SALE_PATTERN = re.compile(r"包み|期待値|シルバー効率|パール箱|1\+1|マイレージ|クーポン")
SKIP_URL_PATTERN = re.compile(
    r"(logo|icon|btn|button|sns|facebook|twitter|youtube|discord|banner_common|footer|header|spacer|blank)",
    re.IGNORECASE,
)

VISION_SYSTEM_PROMPT = """あなたはMMORPG「黒い砂漠」のパール商店・新衣装アーカイブの専門カタログ作成官です。
提供される「衣装画像」と「公式の告知テキスト」から、検索およびAI知識ベース（RAG）用のメタデータを抽出し、指定されたJSON形式のみで出力してください。

【出力JSONスキーマ】
{
  "concept": "衣装のデザインコンセプト要約（80〜140文字の日本語。系統・シルエット・主な装飾・配色・雰囲気を具体的に記述）",
  "style_tags": ["検索用タグを5〜8個"],
  "target_classes": ["対象クラス名の配列。不明な場合は空配列 []"],
  "gimmick": "専用待機モーション・特殊エフェクト・部位着脱などのギミック情報。テキストに記載がない場合は空文字"
}

【style_tags の生成ルール（表記ゆれ防止）】
以下の4つの観点を含め、簡潔な日本語名詞で5〜8個選定してください（先頭に # は付けないこと）。
1. 系統・雰囲気（例: ファンタジー, 和風, 中華風, ゴシック, 鎧系, 現代風, 軍服, ドレス, 水着, カジュアル, 夏衣装, 冬衣装）
2. 形状・アイテム（例: ロングコート, ミニスカート, マント, フード, 軽装, 重装鎧, ローブ, スーツ, 着物, 制服）
3. 配色（必ず「〇〇ベース」の形式に統一。例: 黒ベース, 白ベース, 赤ベース, 青ベース, 金ベース）
4. 特徴的パーツ（例: 翼, レース, 金装飾, ファー, 仮面, リボン, 金属パーツ, 帽子, サングラス）

【厳守事項】
- 画像から視覚的に確認できる特徴のみを記述し、存在しない装飾を推測・創作しないこと。
- target_classes と gimmick は、原則として「公式の告知テキスト」に明記されている事実のみを抽出すること。
- 出力は純粋なJSONオブジェクトのみとし、前置きやコードブロック記法は一切含めないこと。
"""


def load_openai_api_key() -> str:
    env_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if env_key:
        return env_key
    for cfg_path in (BASE_DIR / "config.json", BASE_DIR.parent / "config.json"):
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                key = str(data.get("openai_api_key") or "").strip()
                if key:
                    return key
            except Exception:
                pass
    return ""


def atomic_write_json(path: Path, data: object) -> None:
    """途中中断でも data.json が破損しないよう一時ファイル経由で保存する。"""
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


def is_costume_target(record: dict, quote: dict | None = None) -> bool:
    """新衣装・アバター記事かどうかを判定（包み・セール比較記事の誤爆を除外）"""
    if str(record.get("id") or "").startswith("costume_"):
        return True

    tags_text = " ".join(record.get("tags") or [])
    if record.get("category") in ("公式アップデート", "活動ログ・時給"):
        if "パール商店" not in tags_text:
            return False

    quote_titles = [quote.get("title", "")] if quote else [
        q.get("title", "") for q in (record.get("quotes") or []) if isinstance(q, dict)
    ]
    header_text = " ".join([record.get("title", ""), tags_text, *quote_titles])

    # タイトル・タグ・引用タイトルに明確な新衣装ワードがあれば対象
    if COSTUME_STRICT_PATTERN.search(header_text):
        return True

    body_parts = [record.get("content", "")]
    if quote:
        body_parts.append(quote.get("excerpt", ""))
    else:
        body_parts.extend(
            q.get("excerpt", "") for q in (record.get("quotes") or []) if isinstance(q, dict)
        )
    full_text = f"{header_text} {' '.join(body_parts)}"

    # 包み・期待値・セール比較記事は、本文に「衣装箱」等が含まれても除外
    if NON_COSTUME_SALE_PATTERN.search(full_text):
        return False

    return bool(COSTUME_STRICT_PATTERN.search(full_text))


def extract_article_image_urls(page_url: str) -> list[str]:
    """記事本文から着用見本候補の画像URLを抽出する"""
    resp = requests.get(page_url, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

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
        print(f"  [スキップ] {img_url} ({e})")
        return None


def enrich_costume_images_in_record(record: dict) -> bool:
    """1件のレコード内の引用URLから未取得の着用見本画像を取得して保存する"""
    if is_protected_record(record):
        return False
    quotes = record.get("quotes")
    if not isinstance(quotes, list) or not quotes:
        return False

    updated = False
    rec_images = list(record.get("images") or [])

    for q_idx, quote in enumerate(quotes):
        url = (quote.get("url") or "").strip()
        if not url:
            continue
        if quote.get("images") or rec_images:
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


def _encode_image_for_vision(rel_path: str) -> str | None:
    """ローカル保存済みの衣装画像をリサイズして JPEG Base64 文字列に変換する。"""
    img_path = BASE_DIR / rel_path
    if not img_path.exists():
        return None
    try:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            if max(rgb.size) > VISION_MAX_SIDE:
                rgb.thumbnail((VISION_MAX_SIDE, VISION_MAX_SIDE), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def _pick_representative_images(record: dict) -> list[str]:
    """レコード内から代表画像パスを最大 MAX_VISION_IMAGES 枚選抜する。"""
    paths: list[str] = []
    for p in record.get("images") or []:
        if isinstance(p, str) and p not in paths:
            paths.append(p)
    for q in record.get("quotes") or []:
        for p in q.get("images") or []:
            if isinstance(p, str) and p not in paths:
                paths.append(p)
    if len(paths) <= MAX_VISION_IMAGES:
        return paths
    # 1枚目・中間・後半からバランス良く選出（全体像＋別アングルを拾いやすくする）
    indices = [0, len(paths) // 2, len(paths) - 1]
    picked = []
    for i in indices:
        if paths[i] not in picked:
            picked.append(paths[i])
    return picked[:MAX_VISION_IMAGES]


def enrich_costume_metadata_in_record(record: dict, client, force: bool = False) -> bool:
    """
    ローカル保存済みの衣装画像と告知テキストを gpt-6-luna へ渡し、
    concept / style_tags / target_classes / gimmick を自動生成して記録する。
    """
    if is_protected_record(record):
        return False
    if not is_costume_target(record):
        return False
    if not force and str(record.get("concept") or "").strip():
        return False

    rep_paths = _pick_representative_images(record)
    encoded_imgs = [b64 for p in rep_paths if (b64 := _encode_image_for_vision(p))]
    if not encoded_imgs:
        return False

    title = str(record.get("title") or "").strip()
    content = str(record.get("content") or "").strip()
    user_text = f"【タイトル】\n{title}\n\n【公式告知テキスト】\n{content or '（なし）'}"

    user_content: list[dict] = [{"type": "text", "text": user_text}]
    for b64 in encoded_imgs:
        user_content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/jpeg;base64,{b64}",
                    "detail": "high",
                },
            }
        )

    print(f"AIメタデータ解析中 ({len(encoded_imgs)}枚): {title[:45]}...")
    try:
        try:
            resp = client.chat.completions.create(
                model=VISION_MODEL,
                messages=[
                    {"role": "system", "content": VISION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                response_format={"type": "json_object"},
                reasoning_effort="low",
            )
        except Exception:
            resp = client.chat.completions.create(
                model=VISION_MODEL,
                messages=[
                    {"role": "system", "content": VISION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                response_format={"type": "json_object"},
            )

        raw = (resp.choices[0].message.content or "").strip()
        parsed = json.loads(raw)

        concept = str(parsed.get("concept") or "").strip()
        style_tags = [
            str(t).lstrip("#").strip()
            for t in (parsed.get("style_tags") or [])
            if str(t).strip()
        ]
        target_classes = [
            str(c).strip()
            for c in (parsed.get("target_classes") or [])
            if str(c).strip()
        ]
        gimmick = str(parsed.get("gimmick") or "").strip()

        record["concept"] = concept
        record["style_tags"] = list(dict.fromkeys(style_tags))
        record["target_classes"] = list(dict.fromkeys(target_classes))
        record["gimmick"] = gimmick

        usage = getattr(resp, "usage", None)
        tok_info = (
            f"tok:{getattr(usage, 'prompt_tokens', 0)}+{getattr(usage, 'completion_tokens', 0)}"
            if usage
            else ""
        )
        print(f"  -> 完了: tags={record['style_tags']} {tok_info}")
        return True
    except Exception as e:
        print(f"  [AI解析エラー] {title[:40]}: {e}")
        return False


def main():
    parser = argparse.ArgumentParser(description="衣装画像取得 ＆ gpt-6-luna メタデータ自動生成")
    parser.add_argument("--skip-images", action="store_true", help="新規画像ダウンロードをスキップしてAI解析のみ実行")
    parser.add_argument("--skip-ai", action="store_true", help="AI解析をスキップして画像取得のみ実行")
    parser.add_argument("--force-ai", action="store_true", help="既に concept があるレコードも再解析する")
    parser.add_argument("--limit", type=int, default=0, help="AI解析する最大件数（0=無制限、テスト実行用）")
    args = parser.parse_args()

    if not DATA_FILE.exists():
        print(f"{DATA_FILE} が見つかりません。")
        return

    records = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    img_changed = 0
    ai_changed = 0

    client = None
    if not args.skip_ai:
        api_key = load_openai_api_key()
        if api_key:
            from openai import OpenAI
            client = OpenAI(api_key=api_key)
        else:
            print("⚠ OpenAI APIキーが見つからないため、AIメタデータ解析をスキップします。")

    for rec in records:
        if rec.get("hidden") or is_protected_record(rec):
            continue

        rec_updated = False
        if not args.skip_images and enrich_costume_images_in_record(rec):
            img_changed += 1
            rec_updated = True

        if client is not None and (args.limit <= 0 or ai_changed < args.limit):
            if enrich_costume_metadata_in_record(rec, client, force=args.force_ai):
                ai_changed += 1
                rec_updated = True

        # 1件更新するごとにアトミック保存（途中中断しても進捗が残る）
        if rec_updated:
            atomic_write_json(DATA_FILE, records)

    print(f"\n完了: 画像追加 {img_changed} 件 / AIメタデータ生成 {ai_changed} 件")


if __name__ == "__main__":
    main()
