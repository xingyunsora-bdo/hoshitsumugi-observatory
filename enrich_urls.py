import os
import json
import re
import requests
from pathlib import Path
from bs4 import BeautifulSoup
from openai import OpenAI
from youtube_transcript_api import YouTubeTranscriptApi

DATA_FILE = Path("data.json")
MODEL = os.environ.get("OPENAI_MODEL", "gpt-6-luna")
MAX_ITEMS_PER_RUN = 5  # 1回の自動実行でAI処理する最大件数（コスト暴走防止）
MAX_SOURCE_CHARS = 35000  # 12000 → 35000 に拡大
PROTECTED_SOURCES = {"manual"}


def is_protected_record(record: dict) -> bool:
    """手動追記など、自動処理から保護すべきレコードかどうかを判定する。"""
    return str(record.get("source") or "").strip().lower() in PROTECTED_SOURCES
    
client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])


def fetch_page_text(url):
    """URL先のHTMLを取得し、ナビゲーション等を除いた本文テキストを抽出"""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; HoshitsumugiObservatory/1.0)"}
    res = requests.get(url, headers=headers, timeout=20)
    res.raise_for_status()
    res.encoding = res.apparent_encoding or "utf-8"

    soup = BeautifulSoup(res.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside"]):
        tag.decompose()

    page_title = soup.title.string.strip() if soup.title and soup.title.string else ""
    text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    return page_title, text[:MAX_SOURCE_CHARS]


def process_info_article(url, page_title, page_text):
    """#有益情報・資料：日本語翻訳＋見出し単位の構造化"""
    prompt = f"""以下のWeb記事を日本語に翻訳・整理し、指定のJSON形式のみで出力してください。
固有名詞やゲーム用語（黒い砂漠など）は自然な日本語訳にしてください。

出力JSON形式:
{{
  "title": "記事の分かりやすい日本語タイトル",
  "sections": [
    {{
      "heading": "見出し名",
      "body": "その見出しの翻訳・要約された本文（段落ごとに空行を入れて読みやすくする）"
    }}
  ]
}}

元タイトル: {page_title}
URL: {url}
本文:
{page_text}
"""
    res = client.chat.completions.create(
        model=MODEL,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "あなたは優秀な攻略情報アーキビストです。必ず有効なJSONのみを返してください。"},
            {"role": "user", "content": prompt},
        ],
    )
    return json.loads(res.choices[0].message.content)


def process_memo_quote(memo_content, url, page_title, page_text):
    """#所感・観測メモ：メモの文脈に沿った引用抜粋"""
    prompt = f"""ユーザーの観測メモに貼られた参照URLから、メモの内容の根拠・補足となる重要な箇所を日本語で3〜4行程度に引用抜粋し、指定のJSON形式のみで出力してください。

出力JSON形式:
{{
  "title": "参照記事の日本語タイトル",
  "excerpt": "メモの内容に関連する要点の引用・抜粋（3〜4行程度）"
}}

ユーザーのメモ本文:
{memo_content}

参照URL: {url}
元タイトル: {page_title}
参照記事本文:
{page_text}
"""
    res = client.chat.completions.create(
        model=MODEL,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "あなたは正確な引用抜粋を行う編集アシスタントです。必ず有効なJSONのみを返してください。"},
            {"role": "user", "content": prompt},
        ],
    )
    return json.loads(res.choices[0].message.content)


def extract_youtube_id(url):
    """YouTubeのURLから11文字の動画IDを抽出する"""
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def fetch_youtube_transcript(video_id, max_chars=25000):
    """ダメもとで字幕を取得（日本語→英語の優先順）。失敗時は空文字を返す"""
    try:
        # 新バージョン(v1系)と旧バージョン(v0系)の両方に対応
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            entries = YouTubeTranscriptApi.get_transcript(video_id, languages=["ja", "en"])
            text = " ".join(e.get("text", "") for e in entries)
        else:
            api = YouTubeTranscriptApi()
            entries = api.fetch(video_id, languages=["ja", "en"])
            text = " ".join(e.text for e in entries)
        return text[:max_chars].strip()
    except Exception:
        return ""


def main():
    if not DATA_FILE.exists():
        print("data.json が見つかりません。")
        return

    with open(DATA_FILE, "r", encoding="utf-8") as f:
        records = json.load(f)

    # 既存の引用カードをURLごとにキャッシュしておく
    existing_quotes_by_url = {}
    for rec in records:
        for q in rec.get("quotes", []):
            url_key = q.get("url")
            if url_key and url_key not in existing_quotes_by_url:
                existing_quotes_by_url[url_key] = q

    processed_count = 0
    updated = False

    for item in records:
        if item.get("hidden") or is_protected_record(item):
            continue
        if processed_count >= MAX_ITEMS_PER_RUN:
            break

        category = item.get("category", "")
        if category not in ("有益情報・資料", "所感・観測メモ", "公式アップデート"):
            continue

        urls = item.get("urls", [])
        meta = item.setdefault("meta", {})
        if not urls or meta.get("ai_processed"):
            continue

        print(f"AI処理開始: [{category}] {item['id']}")

        try:
            if category in ("有益情報・資料", "公式アップデート"):
                target_url = urls[0]

                # YouTubeリンクの特別処理
                if "youtube.com" in target_url or "youtu.be" in target_url:
                    raw_title = ""
                    try:
                        oembed = requests.get(
                            "https://www.youtube.com/oembed",
                            params={"url": target_url, "format": "json"},
                            timeout=10,
                        ).json()
                        raw_title = oembed.get("title", "").strip()
                    except Exception:
                        pass

                    # URLを除いた「純粋なメモ部分」が空かどうか判定
                    text_without_urls = item.get("content", "")
                    for u in urls:
                        text_without_urls = text_without_urls.replace(u, "")
                    text_without_urls = text_without_urls.strip()

                    if raw_title:
                        item["title"] = raw_title

                    # メモが空（URLのみ）の場合：ダメもとで字幕から要約を試みる
                    if not text_without_urls:
                        video_id = extract_youtube_id(target_url)
                        transcript = fetch_youtube_transcript(video_id) if video_id else ""

                        if transcript:
                            # 字幕が取れた場合：AIで日本語要約を作成
                            try:
                                res = client.chat.completions.create(
                                    model=MODEL,
                                    messages=[
                                        {
                                            "role": "system",
                                            "content": "YouTube動画の字幕テキストから、重要なポイントを日本語の箇条書きで簡潔に要約してください。余計な前置きは不要です。",
                                        },
                                        {"role": "user", "content": f"動画タイトル: {raw_title}\n\n字幕:\n{transcript}"},
                                    ],
                                )
                                summary = res.choices[0].message.content.strip()
                                item["content"] = f"{summary}\n\n{target_url}"
                                meta["ai_skipped_reason"] = "youtube_transcript_summarized"
                            except Exception:
                                transcript = ""

                        if not transcript and raw_title:
                            # 字幕が取れなかった場合：動画タイトルを日本語に翻訳して補完
                            translated_title = raw_title
                            try:
                                res = client.chat.completions.create(
                                    model=MODEL,
                                    messages=[
                                        {
                                            "role": "system",
                                            "content": "YouTube動画タイトルを自然な日本語に翻訳してください。すでに日本語の場合はそのまま出力し、余計な説明は書かないでください。",
                                        },
                                        {"role": "user", "content": raw_title},
                                    ],
                                )
                                translated_title = res.choices[0].message.content.strip()
                            except Exception:
                                pass

                            item["title"] = translated_title
                            item["content"] = f"{translated_title}\n{target_url}"
                            meta["ai_skipped_reason"] = "youtube_title_fallback"
                    else:
                        meta["ai_skipped_reason"] = "youtube_manual_summary"

                    meta["ai_processed"] = True
                    meta["ai_model"] = MODEL
                    item["meta"] = meta
                    processed_count += 1
                    updated = True
                    print(f"AI処理完了（YouTube）: {item['id']}")
                    continue

                # 通常のWeb記事処理
                page_title, page_text = fetch_page_text(target_url)
                if page_text:
                    result = process_info_article(target_url, page_title, page_text)
                    item["title"] = result.get("title") or page_title
                    item["sections"] = result.get("sections", [])

            elif category == "所感・観測メモ":
                quotes = item.get("quotes", [])
                url_errors = []

                for target_url in urls:
                    # この投稿自体にすでに同じURLのカードがあればスキップ
                    if any(q.get("url") == target_url for q in quotes):
                        continue

                    # 他の過去投稿に同じURLの引用カードがあれば使い回す
                    if target_url in existing_quotes_by_url:
                        quotes.append(existing_quotes_by_url[target_url].copy())
                        continue

                    # YouTubeリンクの特別処理（感想本文は触らず、引用カードだけ生成）
                    if "youtube.com" in target_url or "youtu.be" in target_url:
                        raw_title = ""
                        author_name = ""
                        try:
                            oembed = requests.get(
                                "https://www.youtube.com/oembed",
                                params={"url": target_url, "format": "json"},
                                timeout=10,
                            ).json()
                            raw_title = oembed.get("title", "").strip()
                            author_name = oembed.get("author_name", "").strip()
                        except Exception:
                            pass

                        # ダメもとで字幕を取得し、感想の補足になる1〜2行の短い概要を作成
                        video_id = extract_youtube_id(target_url)
                        transcript = fetch_youtube_transcript(video_id) if video_id else ""
                        quote_excerpt = f"YouTube動画（{author_name}）" if author_name else "YouTube動画"

                        if transcript:
                            try:
                                res = client.chat.completions.create(
                                    model=MODEL,
                                    messages=[
                                        {
                                            "role": "system",
                                            "content": "YouTube動画の字幕から、何についての動画かを日本語で1〜2文（80文字以内）で簡潔に説明してください。",
                                        },
                                        {"role": "user", "content": f"タイトル: {raw_title}\n\n字幕:\n{transcript}"},
                                    ],
                                )
                                quote_excerpt = res.choices[0].message.content.strip()
                            except Exception:
                                pass

                        new_quote = {
                            "url": target_url,
                            "title": raw_title or target_url,
                            "excerpt": quote_excerpt,
                        }
                        quotes.append(new_quote)
                        existing_quotes_by_url[target_url] = new_quote
                        continue

                    # 通常のWeb記事から引用カードを作成
                    try:
                        page_title, page_text = fetch_page_text(target_url)
                        if page_text:
                            result = process_memo_quote(item.get("content", ""), target_url, page_title, page_text)
                            new_quote = {
                                "url": target_url,
                                "title": result.get("title") or page_title or target_url,
                                "excerpt": result.get("excerpt", ""),
                            }
                            quotes.append(new_quote)
                            existing_quotes_by_url[target_url] = new_quote
                    except Exception as e:
                        url_errors.append({"url": target_url, "error": str(e)})

                item["quotes"] = quotes
                if url_errors:
                    meta["ai_url_errors"] = url_errors

            meta["ai_processed"] = True
            meta["ai_model"] = MODEL
            processed_count += 1
            updated = True
            print(f"AI処理完了: {item['id']}")

        except Exception as e:
            print(f"AI処理エラー ({item['id']}): {e}")
            meta["ai_error"] = str(e)
            meta["ai_processed"] = True
            updated = True

    if updated:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
        print(f"data.json を更新しました（処理件数: {processed_count}件）")
    else:
        print("新規のAI処理対象はありませんでした。")


if __name__ == "__main__":
    main()
