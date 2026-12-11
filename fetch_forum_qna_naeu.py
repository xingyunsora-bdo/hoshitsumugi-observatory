import argparse
import json
import os
import random
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from openai import OpenAI

BASE_DIR = Path(__file__).resolve().parent
QNA_DATA_FILE = BASE_DIR / "qna_data.json"
QNA_STATE_FILE = BASE_DIR / "qna_state_naeu.json"

FORUM_BASE_URL = "https://www.naeu.playblackdesert.com"
QNA_LIST_URL = f"{FORUM_BASE_URL}/en-US/Forum/Qna"

UTC = timezone.utc
JST = timezone(timedelta(hours=9))
LOOKBACK_DAYS = 730  # 2年以内
REQUEST_INTERVAL_MIN = 4.5  # Bot保護回避のための待機下限（秒）
REQUEST_INTERVAL_MAX = 7.5  # Bot保護回避のための待機上限（秒）
MAX_CONSECUTIVE_BLOCKS = 3  # 連続ブロック上限（超過時はページを進めず安全中断）
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6-luna")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

AI_NAEU_QNA_SYSTEM_PROMPT = """あなたはMMORPG「黒い砂漠（PC版）」の観測アーカイブ「星紡の天文台」の翻訳・知識ベース編集担当です。
海外公式フォーラム（NA/EU「Oasis of Knowledge」）の質問と回答の原文（英語・スペイン語・フランス語・ドイツ語等）を読み、日本版プレイヤーおよびRAG検索向けに自然な日本語の攻略知識データへ翻訳・整形してください。

【採用基準（is_valid_guide = true にする条件）】
- ゲーム仕様、依頼、装備強化、クラス操作、金策、生活、海洋、UI設定など、日本版（PC版）でも再現性のある解決策が回答に含まれていること。

【除外基準（is_valid_guide = false にする条件）】
- 回答が「分からない」「サポートへ問い合わせて（Submit a ticket）」のみで未解決のもの
- NA/EUサーバー固有の話題（サマータイム/DSTの時差、Acoin・Steam・Explorer Edition等の海外課金/決済トラブル、SA/NA/EU間の地域制限・アカウント移行、海外メンテナンス障害）
- コンソール版（PS/Xbox）やモバイル版（Black Desert Mobile）限定の仕様質問
- 回答内容が明らかに誤っている、または単なる雑談で終わっているもの

【翻訳・整形ルール（日本版公式用語・RAG自己完結化）】
1. すべての出力項目（title / question_summary / answer_summary / tags）を自然な日本語で出力すること。
2. ゲーム内用語は必ず黒い砂漠日本版の公式表記へ翻訳すること（例: Tuvala→トゥバラ、Blackstar→ブラックスター、Godr-Ayed→ゴッドアイド、Caphras→カプラス、Cron Stone→クロン石、Agris Fever→アグリスの熱気、Central Market→統合取引所、Tag character→キャラクター転換、Succession→伝承、Awakening→覚醒、Blue Battlefield→青の戦場、Node→拠点、Worker→労働者、Node War→拠点戦、Elvia→エルビア、Krogdalo→クログダル、Carrack→重帆船、Barter→物々交換、Arborvitae→コノテガシワ 等）。
3. 確信が持てない固有名詞は、日本語訳の後ろに原語を丸括弧で添えてもよい。原文にない推測は絶対に書かないこと。
4. question_summary: 質問文の指示語を補い、前提条件や状況が単体で分かる1〜2文の日本語に整える。
5. answer_summary: 複数回答がある場合は最も正確・具体的な解決策（ベストアンサー優先）を統合し、手順・条件が分かる形で簡潔な日本語にまとめる。
6. tags: 日本語タグを3〜5個（公式名称＋日本プレイヤーが検索しそうな別名。先頭に # は付けない）。

【出力JSONスキーマ】
{
  "is_valid_guide": true,
  "title": "内容が一目で分かる日本語タイトル（40文字以内）",
  "question_summary": "自己完結した質問の要点（日本語）",
  "answer_summary": "確定した解決策・手順の要約（日本語）",
  "tags": ["タグ1", "タグ2", "タグ3"]
}
※出力は純粋なJSONオブジェクトのみとし、Markdown記法は含めないでください。
"""

_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_RE_EN_MONTH_DATE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\.?\s+(\d{1,2}),?\s+(20\d{2})(?:\s+(\d{1,2}):(\d{2}))?",
    re.I,
)
_RE_ISO_DATE = re.compile(r"(20\d{2})[./-](\d{1,2})[./-](\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?")


class BotBlockedError(RuntimeError):
    """Incapsula等のBot保護により取得できなかった際の例外。"""


def sleep_jitter(min_sec: float = REQUEST_INTERVAL_MIN, max_sec: float = REQUEST_INTERVAL_MAX) -> None:
    time.sleep(random.uniform(min_sec, max_sec))


def atomic_write_json(path: Path, data: object) -> None:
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
    default_state = {
        "backfill_completed": False,
        "next_backfill_page": 1,
        "known_topics": {},  # {question_no: {"answer_count": int, "updated": str}}
        "last_run_at": None,
    }
    if not QNA_STATE_FILE.exists():
        return default_state
    try:
        data = json.loads(QNA_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k, v in default_state.items():
                data.setdefault(k, v)
            return data
    except Exception:
        pass
    return default_state


def _is_bot_blocked_html(html: str) -> bool:
    low = (html or "").lower()
    if len(low) < 5000 and any(
        sig in low
        for sig in ("_incapsula_resource", "incapsula incident", "request unsuccessful", "reese84", "datadome")
    ):
        return True
    return False


class PageFetcher:
    """requests と Bot対策強化済み Playwright Chromium を切り替えられる取得クラス。"""

    def __init__(self, use_playwright: bool = False):
        self.use_playwright = use_playwright
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

        if self.use_playwright:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
            )
            self._reset_context()

    def _reset_context(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        self._context = self._browser.new_context(
            user_agent=HEADERS["User-Agent"],
            locale="en-US",
            timezone_id="UTC",
            viewport={"width": 1280, "height": 900},
        )
        self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self._page = self._context.new_page()

    def get_html(self, url: str, params: dict | None = None, max_retries: int = 2) -> tuple[int, str]:
        if params:
            req = requests.Request("GET", url, params=params).prepare()
            target_url = req.url or url
        else:
            target_url = url

        if not self.use_playwright or self._page is None:
            resp = self.session.get(target_url, timeout=25)
            resp.raise_for_status()
            if _is_bot_blocked_html(resp.text):
                raise BotBlockedError(f"Bot保護検知: {target_url}")
            return resp.status_code, resp.text

        for attempt in range(max_retries + 1):
            resp = self._page.goto(target_url, wait_until="domcontentloaded", timeout=35000)
            self._page.wait_for_timeout(2000)
            html = self._page.content()
            status = resp.status if resp else 200

            # IncapsulaのJSチャレンジ画面なら自動リダイレクト完了を待つ
            if _is_bot_blocked_html(html):
                self._page.wait_for_timeout(6000)
                html = self._page.content()

            if not _is_bot_blocked_html(html):
                return status, html

            if attempt < max_retries:
                wait_sec = 15 + attempt * 10
                print(f"  [Bot保護待機] チャレンジ未完了のため {wait_sec}秒 クールダウンして再試行します ({attempt + 1}/{max_retries})...")
                time.sleep(wait_sec)
                self._reset_context()

        raise BotBlockedError(f"Bot保護検知（リトライ上限）: {target_url}")

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass


def parse_naeu_datetime(text: str, now_jst: datetime, prefer_last: bool = False) -> datetime | None:
    """NA/EU の日時表記（Dec 7, 2026 (UTC) / 3 Days ago / 5 hours ago / YYYY-MM-DD）を JST へ変換。"""
    s = str(text or "").strip()
    if not s:
        return None

    en_matches = list(_RE_EN_MONTH_DATE.finditer(s))
    if en_matches:
        m = en_matches[-1] if prefer_last else en_matches[0]
        mo = _MONTH_MAP.get(m.group(1).lower())
        if mo:
            d = int(m.group(2))
            y = int(m.group(3))
            hh = int(m.group(4)) if m.group(4) else 0
            mm = int(m.group(5)) if m.group(5) else 0
            return datetime(y, mo, d, hh, mm, tzinfo=UTC).astimezone(JST)

    iso_matches = list(_RE_ISO_DATE.finditer(s))
    if iso_matches:
        m = iso_matches[-1] if prefer_last else iso_matches[0]
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else 0
        mm = int(m.group(5)) if m.group(5) else 0
        return datetime(y, mo, d, hh, mm, tzinfo=UTC).astimezone(JST)

    m_min = re.search(r"(\d+)\s*(?:min|mins|minute|minutes)\s*ago", s, re.I)
    if m_min:
        return now_jst - timedelta(minutes=int(m_min.group(1)))

    m_hour = re.search(r"(\d+)\s*(?:hr|hrs|hour|hours)\s*ago", s, re.I)
    if m_hour:
        return now_jst - timedelta(hours=int(m_hour.group(1)))

    m_day = re.search(r"(\d+)\s*(?:day|days)\s*ago", s, re.I)
    if m_day:
        return now_jst - timedelta(days=int(m_day.group(1)))

    if re.search(r"\bjust\s+now\b|\ba\s+moment\s+ago\b", s, re.I):
        return now_jst

    return None


def fetch_qna_list_page(fetcher: PageFetcher, page: int, now_jst: datetime) -> list[dict]:
    """NA/EU Oasis of Knowledge 一覧ページから質問URL・回答数・投稿日を取得する。"""
    params = {
        "_pageNo": page,
        "_pageSize": 15,
        "_searchType": 0,
        "_sortType": 0,
        "_filterType": 0,
    }
    status_code, html = fetcher.get_html(QNA_LIST_URL, params=params)
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(strip=True) if soup.title else "(titleなし)"
    items = []
    seen_nos = set()

    for a in soup.select('a[href*="_questionNo="]'):
        href = a.get("href") or ""
        full_url = urljoin(FORUM_BASE_URL, href)
        qs = parse_qs(urlparse(full_url).query)
        q_no = (qs.get("_questionNo") or [""])[0].strip()
        if not q_no or q_no in seen_nos:
            continue
        seen_nos.add(q_no)

        row = a.find_parent(["li", "tr"]) or a.find_parent("div")
        row_text = row.get_text(" ", strip=True) if row else a.get_text(" ", strip=True)

        answer_count: int | None = None
        if row:
            ans_el = row.select_one('[class*="answer"], [class*="reply"], [class*="comment"]')
            if ans_el:
                m_el = re.search(r"(\d+)", ans_el.get_text(" ", strip=True))
                if m_el:
                    answer_count = int(m_el.group(1))

        if answer_count is None:
            m_after_date = re.search(r"(?:ago|\(UTC\))\s+(\d+)\s+\S", row_text, re.I)
            if m_after_date:
                answer_count = int(m_after_date.group(1))
            else:
                m_ans = re.search(r"(?:Reply|Replies|Answer|Answers)\s*[:：]?\s*(\d+)", row_text, re.I)
                if m_ans:
                    answer_count = int(m_ans.group(1))

        posted_dt = parse_naeu_datetime(row_text, now_jst, prefer_last=True)
        items.append({
            "question_no": q_no,
            "url": f"{FORUM_BASE_URL}/en-US/Forum/Qna/Detail?_questionNo={q_no}",
            "raw_title": a.get_text(" ", strip=True),
            "answer_count": answer_count,
            "posted_dt": posted_dt,
        })

    print(f"  [NA/EU一覧解析] HTTP {status_code} / HTML {len(html)}文字 / title={page_title} / 検出: {len(items)}件")
    for preview in items[:3]:
        print(
            f"    例: questionNo={preview['question_no']} / 回答数={preview['answer_count']} "
            f"/ 日付={preview['posted_dt']} / {preview['raw_title'][:36]}"
        )

    return items


def fetch_qna_detail(fetcher: PageFetcher, url: str, now_jst: datetime) -> dict | None:
    """個別質問ページから質問本文・投稿日時・回答一覧・ベストアンサー有無を取得する。"""
    _status_code, html = fetcher.get_html(url)
    soup = BeautifulSoup(html, "html.parser")

    q_container = soup.select_one(
        ".qna_question, .question_area, .question_wrap, .question_box, .view_detail_area, .board_view"
    )
    scope = q_container or soup

    title_el = scope.select_one(
        ".question_title, .qna_title, .topic_title, .view_title, h2, h3"
    )
    raw_title = title_el.get_text(" ", strip=True) if title_el else ""

    body_el = scope.select_one(
        ".question_desc, .question_cont, .qna_desc, .contents_area, .fr-view, .topic_desc, .view_cont, .board_view_cont, article"
    )
    raw_question = body_el.get_text("\n", strip=True) if body_el else ""

    date_el = scope.select_one(".date, .question_date, .topic_date, .view_date, time")
    asked_dt = parse_naeu_datetime(date_el.get_text(" ", strip=True) if date_el else "", now_jst)

    raw_answers: list[str] = []
    is_accepted = False
    answered_dt = None

    answer_nodes = soup.select(
        ".answer_list > li, .qna_answer_list > li, .answer_item, .answer_box, "
        ".comment_list > li, .reply_list > li, .comment_item"
    )

    if not answer_nodes:
        wrap_nodes = soup.select("[class*='answer_wrap']")
        if wrap_nodes:
            direct_items = soup.select("[class*='answer_wrap'] > ul > li, [class*='answer_wrap'] > ol > li")
            valid_direct = [
                el for el in direct_items
                if not el.find_parent(class_=re.compile(r"(fr-view|editor|desc|cont|body|text)", re.I))
            ]
            answer_nodes = valid_direct if valid_direct else wrap_nodes

    for node in answer_nodes:
        node_text = node.get_text(" ", strip=True)
        if any(k in node_text.lower() for k in ("best answer", "selected", "accepted", "adopted", "solved")):
            is_accepted = True

        body_els = node.select(
            ".answer_desc, .answer_cont, .contents_area, .fr-view, .comment_desc, .reply_cont, .comment_text"
        )
        if body_els:
            body_ids = {id(el) for el in body_els}
            top_body_els = [el for el in body_els if not any(id(p) in body_ids for p in el.parents)]
            for b_el in top_body_els:
                ans_text = b_el.get_text("\n", strip=True).strip()
                if ans_text and ans_text != raw_question and ans_text not in raw_answers:
                    raw_answers.append(ans_text)
        else:
            ans_text = node.get_text("\n", strip=True).strip()
            if ans_text and ans_text != raw_question and ans_text not in raw_answers:
                raw_answers.append(ans_text)

        for c_date_el in node.select(".date, .answer_date, .comment_date, time"):
            c_dt = parse_naeu_datetime(c_date_el.get_text(" ", strip=True), now_jst)
            if c_dt and (answered_dt is None or c_dt > answered_dt):
                answered_dt = c_dt

    if not raw_question or not raw_answers:
        found_classes = sorted({
            c for tag in soup.select("[class]") for c in tag.get("class", [])
            if any(k in c.lower() for k in ("qna", "quest", "answ", "reply", "comm", "cont", "desc", "view"))
        })[:20]
        print(
            f"  [NA/EU詳細診断] url={url} / 質問文字数={len(raw_question)} / 回答検出={len(raw_answers)}件 "
            f"/ 候補クラス={found_classes}"
        )

    if not raw_question:
        return None

    return {
        "raw_title": raw_title,
        "raw_question": raw_question,
        "raw_answers": raw_answers,
        "is_accepted": is_accepted,
        "asked_dt": asked_dt,
        "answered_dt": answered_dt,
    }


def translate_and_format_qna_with_ai(client: OpenAI, detail: dict) -> dict | None:
    """NA/EU の多言語 Q&A を日本版公式用語へ翻訳・有効判定・要約する。"""
    payload = {
        "title": detail["raw_title"],
        "question": detail["raw_question"][:3000],
        "answers": [a[:2000] for a in detail["raw_answers"][:20]],
        "is_accepted": detail["is_accepted"],
    }
    try:
        resp = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": AI_NAEU_QNA_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
            ],
            response_format={"type": "json_object"},
        )
        parsed = json.loads((resp.choices[0].message.content or "").strip())
        if not parsed.get("is_valid_guide"):
            return None
        return parsed
    except Exception as e:
        print(f"  [AI翻訳・整形エラー] {e}")
        return None


def main():
    parser = argparse.ArgumentParser(description="NA/EU 知識のオアシスから2年以内のQ&Aを翻訳収集して qna_data.json へ統合")
    parser.add_argument("--max-pages", type=int, default=2, help="1回の実行で巡回する最大ページ数")
    parser.add_argument("--reset-backfill", action="store_true", help="1ページ目から2年分の再スキャンを行う")
    parser.add_argument("--use-playwright", action="store_true", help="Bot保護回避のためPlaywright Chromiumを使用する")
    args = parser.parse_args()

    openai_api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not openai_api_key:
        print("⚠ OPENAI_API_KEY が未設定のため終了します。")
        return

    client = OpenAI(api_key=openai_api_key)
    fetcher = PageFetcher(use_playwright=args.use_playwright)

    try:
        now_jst = datetime.now(JST)
        cutoff_dt = now_jst - timedelta(days=LOOKBACK_DAYS)
        state = load_state()

        if args.reset_backfill:
            state["backfill_completed"] = False
            state["next_backfill_page"] = 1

        start_page = 1 if state["backfill_completed"] else int(state.get("next_backfill_page") or 1)
        end_page = start_page + args.max_pages - 1

        existing_records: list[dict] = []
        if QNA_DATA_FILE.exists():
            existing_records = json.loads(QNA_DATA_FILE.read_text(encoding="utf-8"))
        record_map = {str(r["id"]): r for r in existing_records if r.get("id")}

        known_topics: dict = state["known_topics"]
        reached_2year_limit = False
        aborted_by_bot_block = False
        consecutive_blocks = 0
        added_or_updated = 0

        mode_label = "Playwright" if args.use_playwright else "requests"
        print(
            f"NA/EU Q&A収集開始 ({mode_label}): Page {start_page}〜{end_page} "
            f"/ 基準日: {cutoff_dt.strftime('%Y-%m-%d')} 以降"
        )

        for page in range(start_page, end_page + 1):
            print(f"--- NA/EU 一覧 Page {page} を取得中 ---")
            try:
                list_items = fetch_qna_list_page(fetcher, page, now_jst)
            except BotBlockedError as e:
                print(f"[NA/EU一覧Bot保護] Page {page}: {e}")
                aborted_by_bot_block = True
                break
            except Exception as e:
                print(f"[NA/EU一覧取得エラー] Page {page}: {e}")
                break

            if not list_items:
                print("一覧からスレッドを検出できなかったため終了します。")
                break

            page_had_block = False

            for item in list_items:
                qno = item["question_no"]
                posted_dt = item["posted_dt"]

                if posted_dt and posted_dt < cutoff_dt:
                    print(f"2年前の境界（{posted_dt.strftime('%Y-%m-%d')}）に到達したため巡回を終了します。")
                    reached_2year_limit = True
                    break

                if item["answer_count"] == 0:
                    continue

                prev = known_topics.get(qno)
                if (
                    prev
                    and item["answer_count"] is not None
                    and int(prev.get("answer_count", 0)) >= item["answer_count"]
                ):
                    continue

                sleep_jitter()
                try:
                    detail = fetch_qna_detail(fetcher, item["url"], now_jst)
                    consecutive_blocks = 0
                except BotBlockedError as e:
                    consecutive_blocks += 1
                    page_had_block = True
                    print(f"  [Bot保護検知] {e} (連続 {consecutive_blocks}/{MAX_CONSECUTIVE_BLOCKS})")
                    if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                        print("  [安全中断] 連続ブロック上限に達したため、今回のページ位置を保持して終了します。")
                        aborted_by_bot_block = True
                        break
                    continue
                except Exception as e:
                    print(f"  [NA/EU詳細取得エラー] questionNo={qno}: {e}")
                    continue

                if not detail or not detail["raw_answers"]:
                    continue

                asked_dt = detail["asked_dt"] or posted_dt or now_jst
                if asked_dt < cutoff_dt:
                    reached_2year_limit = True
                    break

                if prev and int(prev.get("answer_count", 0)) >= len(detail["raw_answers"]):
                    continue

                ai_res = translate_and_format_qna_with_ai(client, detail)
                known_topics[qno] = {
                    "answer_count": len(detail["raw_answers"]),
                    "updated": now_jst.isoformat(),
                }

                if not ai_res:
                    print(f"  [除外] naeu_{qno}（未解決・海外固有・ノイズ判定）")
                    continue

                rec_id = f"qna_naeu_{qno}"
                tags = []
                for t in ["Q&A", "海外Q&A", *[str(x) for x in (ai_res.get("tags") or [])]]:
                    cleaned = t.lstrip("#").strip()
                    if cleaned and f"#{cleaned}" not in tags:
                        tags.append(f"#{cleaned}")

                answered_iso = (detail["answered_dt"] or asked_dt).isoformat()
                record_map[rec_id] = {
                    "id": rec_id,
                    "question_no": qno,
                    "region": "NA/EU",
                    "source": "forum_qna_naeu",
                    "category": "Q&A・攻略知識",
                    "title": str(ai_res.get("title") or detail["raw_title"] or item["raw_title"]).strip(),
                    "author": "知識のオアシス NA/EU（翻訳収集）",
                    "timestamp": asked_dt.isoformat(),
                    "answered_at": answered_iso,
                    "updated_at": now_jst.isoformat() if prev else None,
                    "source_url": item["url"],
                    "is_accepted": detail["is_accepted"],
                    "answer_count": len(detail["raw_answers"]),
                    "tags": tags,
                    "sections": [
                        {"heading": "質問の要点・前提状況", "body": str(ai_res.get("question_summary") or "").strip()},
                        {"heading": "回答・解決策", "body": str(ai_res.get("answer_summary") or "").strip()},
                    ],
                    "raw_title": detail["raw_title"],
                    "raw_question": detail["raw_question"],
                    "raw_answers": detail["raw_answers"],
                    "meta": {
                        "ai_processed": True,
                        "ai_translated": True,
                        "ai_model": OPENAI_MODEL,
                        "region": "NA/EU",
                        "is_accepted_answer": detail["is_accepted"],
                    },
                    "hidden": False,
                }
                added_or_updated += 1
                print(f"  [保存] {rec_id}: {record_map[rec_id]['title']}")

            if reached_2year_limit or aborted_by_bot_block:
                break

            # このページで1件でもBot保護による取りこぼしがあれば次ページへ進めない
            if not page_had_block:
                state["next_backfill_page"] = page + 1
            else:
                print(f"  [進捗維持] Page {page} に未取得分が残ったため、次回も同じページから再確認します。")

            sleep_jitter()

        if reached_2year_limit:
            state["backfill_completed"] = True
            state["next_backfill_page"] = 1

        state["last_run_at"] = now_jst.isoformat()
        atomic_write_json(QNA_STATE_FILE, state)

        if added_or_updated > 0:
            merged = sorted(record_map.values(), key=lambda x: str(x.get("timestamp") or ""), reverse=True)
            atomic_write_json(QNA_DATA_FILE, merged)
            print(f"完了: NA/EU {added_or_updated} 件を翻訳保存し、qna_data.json（日・海外合計 {len(merged)} 件）を更新しました。")
        else:
            print("新規または回答追加のあった有効な NA/EU Q&A はありませんでした。")
    finally:
        fetcher.close()


if __name__ == "__main__":
    main()
