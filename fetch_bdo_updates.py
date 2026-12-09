import json
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ===== 設定 =====
LIST_URL = "https://blackdesert.pearlabyss.com/JP/ja-JP/News/Notice"
CATEGORY_NO = "2"           # 2 = アップデート
MAX_ITEMS_PER_RUN = 5       # 1回の実行で追加する最大件数
MONTHS_BACK_DAYS = 180      # 過去6か月（180日）
MAX_LIST_PAGES = 20         # 無限ループ防止の上限ページ数
WAIT_RANGE = (2.5, 4.5)     # リクエスト間隔（秒）

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data.json"

# ※fetch_discord.pyの非表示化処理を避けるため "discord" 以外にする
DEFAULT_SOURCE = "official_update"
DEFAULT_AUTHOR = "公式アップデート"
PROTECTED_SOURCES = {"manual"}


def is_protected_record(record: dict) -> bool:
    """手動追記など、自動処理から保護すべきレコードかどうかを判定する。"""
    return str(record.get("source") or "").strip().lower() in PROTECTED_SOURCES

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}


def load_data_json() -> list:
    if not DATA_FILE.exists():
        return []
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_data_json(records: list) -> None:
    """timestamp降順で整列して data.json に保存"""
    records.sort(key=lambda x: x.get("timestamp") or "", reverse=True)
    DATA_FILE.write_text(
        json.dumps(records, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def extract_board_no(text: str):
    m = re.search(r"_boardNo=(\d+)", text or "")
    return m.group(1) if m else None


def collect_existing_board_nos(records: list) -> set:
    """data.json内の全レコード（手動追記・Discord・既取得アプデ）から _boardNo を収集"""
    existing = set()
    for item in records:
        item_id = str(item.get("id", ""))
        if item_id.startswith("bdo_update_"):
            existing.add(item_id.replace("bdo_update_", ""))

        for u in item.get("urls", []) or []:
            bno = extract_board_no(u)
            if bno:
                existing.add(bno)

        for q in item.get("quotes", []) or []:
            bno_q = extract_board_no(q.get("url", ""))
            if bno_q:
                existing.add(bno_q)

        bno_c = extract_board_no(item.get("content", ""))
        if bno_c:
            existing.add(bno_c)
    return existing


def parse_date_from_text(text: str):
    """テキストから YYYY.MM.DD / YYYY-MM-DD / YYYY年MM月DD日 を抽出"""
    m = re.search(r"(20\d{2})[.\-/年]\s*(\d{1,2})[.\-/月]\s*(\d{1,2})", text or "")
    if not m:
        return None
    y, mo, d = map(int, m.groups())
    try:
        return datetime(y, mo, d)
    except ValueError:
        return None


def safe_get(session: requests.Session, url: str, params=None) -> requests.Response:
    """ウェイト付きGETリクエスト（403/429時は即中断）"""
    time.sleep(random.uniform(*WAIT_RANGE))
    resp = session.get(url, params=params, headers=HEADERS, timeout=20)
    if resp.status_code in (403, 429):
        raise RuntimeError(f"アクセス制限を検知したため安全に中断しました (HTTP {resp.status_code})")
    resp.raise_for_status()
    return resp


def extract_list_entries(html: str) -> list[dict]:
    """一覧ページから _boardNo・タイトル・URL・公開日を抽出"""
    soup = BeautifulSoup(html, "html.parser")
    entries = []
    seen = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "Notice/Detail" not in href or "_boardNo=" not in href:
            continue

        full_url = urljoin(LIST_URL, href)
        qs = parse_qs(urlparse(full_url).query)
        board_no = qs.get("_boardNo", [None])[0]
        if not board_no or board_no in seen:
            continue
        seen.add(board_no)

        raw_text = " ".join(a.get_text(" ", strip=True).split())
        date_obj = parse_date_from_text(raw_text)
        if not date_obj and a.parent:
            date_obj = parse_date_from_text(a.parent.get_text(" ", strip=True))

        title_el = a.find(["strong", "span", "p"], class_=re.compile(r"title|subject|tit", re.I))
        title = title_el.get_text(" ", strip=True) if title_el else raw_text

        entries.append({
            "board_no": str(board_no),
            "title": title,
            "url": full_url,
            "list_date": date_obj,
        })

    return entries


def fetch_detail_date(session: requests.Session, url: str):
    """一覧で日付が取れなかった場合のみ詳細ページから公開日を取得"""
    resp = safe_get(session, url)
    soup = BeautifulSoup(resp.text, "html.parser")
    meta_area = soup.find(class_=re.compile(r"date|info|view_top|detail_top", re.I))
    if meta_area:
        parsed = parse_date_from_text(meta_area.get_text(" ", strip=True))
        if parsed:
            return parsed
    return parse_date_from_text(soup.get_text(" ", strip=True)[:1500])


def build_pending_record(board_no: str, title: str, url: str, pub_dt: datetime) -> dict:
    """enrich_urls.py でそのまま処理できる未処理レコードを作成"""
    timestamp = pub_dt.strftime("%Y-%m-%dT00:00:00+00:00") if pub_dt else ""
    return {
        "id": f"bdo_update_{board_no}",
        "source": DEFAULT_SOURCE,
        "category": "公式アップデート",
        "title": title,
        "author": DEFAULT_AUTHOR,
        "timestamp": timestamp,
        "updated_at": None,
        "source_url": "",
        "tags": [],
        "urls": [url],
        "reactions": [],
        "content": url,
        "images": [],
        "sections": [],
        "meta": {
            "ai_processed": False,
        },
        "quotes": [],
        "hidden": False,
    }


def main():
    cutoff_date = datetime.now() - timedelta(days=MONTHS_BACK_DAYS)
    records = load_data_json()
    existing_board_nos = collect_existing_board_nos(records)
    protected_ids = {
        str(item.get("id") or "").strip()
        for item in records
        if is_protected_record(item) and item.get("id")
    }
    
    added_count = 0
    reached_cutoff = False

    print(f"対象期間: {cutoff_date.strftime('%Y-%m-%d')} 以降（1回最大 {MAX_ITEMS_PER_RUN} 件）")
    print(f"data.json 既存レコード数: {len(records)} 件")

    session = requests.Session()

    try:
        for page in range(1, MAX_LIST_PAGES + 1):
            if added_count >= MAX_ITEMS_PER_RUN or reached_cutoff:
                break

            print(f"\n一覧ページ {page} を確認中...")
            resp = safe_get(
                session,
                LIST_URL,
                params={
                    "_categoryNo": CATEGORY_NO,
                    "_pageNo": page,
                    "_searchType": "2",
                    "_checkDisplayDate": "True",
                },
            )
            entries = extract_list_entries(resp.text)

            if not entries:
                print("記事が見つかりませんでした。終了します。")
                break

            for entry in entries:
                if added_count >= MAX_ITEMS_PER_RUN:
                    break

                board_no = entry["board_no"]
                pub_dt = entry["list_date"]

                # 一覧上で6か月より古いと分かる場合は即終了
                if pub_dt and pub_dt < cutoff_date:
                    reached_cutoff = True
                    print(f"6か月前 ({cutoff_date.strftime('%Y-%m-%d')}) より古い記事に到達しました。")
                    break

                # Discord経由または過去実行で取得済みならスキップ
                if board_no in existing_board_nos:
                    # 手動追記・Discord経由・過去実行で登録済みの記事、または保護IDと衝突する場合はスキップ
                    candidate_id = f"bdo_update_{board_no}"
                    if board_no in existing_board_nos or candidate_id in protected_ids:
                        continue

                # 一覧で日付が取れなかった場合のみ詳細ページを確認
                if not pub_dt:
                    pub_dt = fetch_detail_date(session, entry["url"])
                    if pub_dt and pub_dt < cutoff_date:
                        reached_cutoff = True
                        print(f"公開日 {pub_dt.strftime('%Y-%m-%d')} が6か月より古いため終了します。")
                        break

                new_rec = build_pending_record(
                    board_no=board_no,
                    title=entry["title"],
                    url=entry["url"],
                    pub_dt=pub_dt,
                )
                records.append(new_rec)
                existing_board_nos.add(board_no)
                added_count += 1

                date_disp = pub_dt.strftime("%Y-%m-%d") if pub_dt else "日付不明"
                print(f"  追加 ({added_count}/{MAX_ITEMS_PER_RUN}): [{board_no}] {date_disp} {entry['title'][:40]}")

    except RuntimeError as e:
        print(f"\n[警告] {e}")

    if added_count > 0:
        save_data_json(records)
        print(f"\ndata.json を更新しました（新規追加: {added_count} 件 / 合計: {len(records)} 件）")
        print("→ 続けて enrich_urls.py を実行すると、追加分が自動でAI整形されます。")
    else:
        print("\n新規の未取得アップデートはありませんでした。")

    if reached_cutoff:
        print("★ 過去6か月分の取得が完了しました。")


if __name__ == "__main__":
    main()
