import argparse
import json
import os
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
QNA_STATE_FILE = BASE_DIR / "qna_state.json"

FORUM_BASE_URL = "https://blackdesert.pearlabyss.com"
QNA_LIST_URL = f"{FORUM_BASE_URL}/JP/ja-JP/Forum/ForumQna"

JST = timezone(timedelta(hours=9))
LOOKBACK_DAYS = 730  # 2年以内
REQUEST_INTERVAL_SEC = 2.0  # 公式サーバー負荷配慮の待機時間
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6-luna")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

AI_QNA_SYSTEM_PROMPT = """あなたはMMORPG「黒い砂漠（PC版）」の観測アーカイブ「星紡の天文台」の知識ベース編集担当です。
公式フォーラム「知識のオアシス」の質問と回答の原文を読み、初心者の攻略質問にAI（RAG）が正確に答えるための知識データへ整形してください。

【採用基準（is_valid_guide = true にする条件）】
- ゲーム仕様、依頼、装備強化、金策、生活、海洋、UI操作など、他のプレイヤーにも再現性のある解決策が回答に含まれていること。

【除外基準（is_valid_guide = false にする条件）】
- 回答が「分からない」「運営に問い合わせて」のみで未解決のもの
- 一時的なメンテナンス・サーバー障害・個別PC環境の不具合報告
- 回答内容が明らかに誤っている、または単なる雑談で終わっているもの

【整形ルール（RAG自己完結化）】
1. question_summary: 質問文の「これ」「あれ」などの指示語を補い、質問者の進行度や前提条件が単体で分かる1〜2文に整える。
2. answer_summary: 複数回答がある場合は最も正確・具体的な解決策（ベストアンサー優先）を統合し、正式名称・前提条件・手順が分かる形で簡潔にまとめる。原文にない推測は書かない。
3. tags: 内容を表す日本語タグを3〜5個（正式名称＋初心者が検索しそうな別名。先頭に # は付けない）。

【出力JSONスキーマ】
{
  "is_valid_guide": true,
  "title": "内容が一目で分かる日本語タイトル（40文字以内）",
  "question_summary": "自己完結した質問の要点",
  "answer_summary": "確定した解決策・手順の要約",
  "tags": ["タグ1", "タグ2", "タグ3"]
}
※出力は純粋なJSONオブジェクトのみとし、Markdown記法は含めないでください。
"""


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


def parse_forum_datetime(text: str, now_jst: datetime) -> datetime | None:
    """フォーラムの日時表記（YYYY.MM.DD / YYYY-MM-DD / 〇時間前 / 〇日前）を JST の datetime に変換。"""
    s = str(text or "").strip()
    if not s:
        return None

    m_min = re.search(r"(\d+)\s*分前", s)
    if m_min:
        return now_jst - timedelta(minutes=int(m_min.group(1)))

    m_hour = re.search(r"(\d+)\s*時間前", s)
    if m_hour:
        return now_jst - timedelta(hours=int(m_hour.group(1)))

    m_day = re.search(r"(\d+)\s*日前", s)
    if m_day:
        return now_jst - timedelta(days=int(m_day.group(1)))

    m_date = re.search(r"(20\d{2})[./-](\d{1,2})[./-](\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?", s)
    if m_date:
        y, mo, d = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        hh = int(m_date.group(4)) if m_date.group(4) else 0
        mm = int(m_date.group(5)) if m_date.group(5) else 0
        return datetime(y, mo, d, hh, mm, tzinfo=JST)

    return None


def fetch_qna_list_page(session: requests.Session, page: int, now_jst: datetime) -> list[dict]:
    """知識のオアシス一覧ページから質問URL・回答数・投稿日を取得する。"""
    params = {
        "_pageNo": page,
        "_pageSize": 15,
        "_searchType": 0,
        "_sortType": 0,
        "_filterType": 0,
    }
    resp = session.get(QNA_LIST_URL, params=params, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    page_title = soup.title.get_text(strip=True) if soup.title else "(titleなし)"
    items = []
    seen_nos = set()

    # 実URLは ForumQna/Detail?_questionNo=XXXXXX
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

        # 回答数の抽出（一覧では日付(UTC+9)の直後や専用要素に数字が入る）
        answer_count: int | None = None
        if row:
            ans_el = row.select_one('[class*="answer"], [class*="reply"], [class*="comment"]')
            if ans_el:
                m_el = re.search(r"(\d+)", ans_el.get_text(" ", strip=True))
                if m_el:
                    answer_count = int(m_el.group(1))

        if answer_count is None:
            m_utc = re.search(r"\(UTC\+9\)\s*(\d+)\b", row_text)
            if m_utc:
                answer_count = int(m_utc.group(1))
            else:
                m_ans = re.search(r"(?:回答|コメント)\s*[:：]?\s*(\d+)", row_text)
                if m_ans:
                    answer_count = int(m_ans.group(1))

        posted_dt = parse_forum_datetime(row_text, now_jst)
        items.append({
            "question_no": q_no,
            "url": f"{FORUM_BASE_URL}/JP/ja-JP/Forum/ForumQna/Detail?_questionNo={q_no}",
            "raw_title": a.get_text(" ", strip=True),
            "answer_count": answer_count,
            "posted_dt": posted_dt,
        })

    print(f"  [一覧解析] HTTP {resp.status_code} / HTML {len(resp.text)}文字 / title={page_title} / 検出: {len(items)}件")
    for preview in items[:3]:
        print(
            f"    例: questionNo={preview['question_no']} / 回答数={preview['answer_count']} "
            f"/ 日付={preview['posted_dt']} / {preview['raw_title'][:28]}"
        )

    return items


def fetch_qna_detail(session: requests.Session, url: str, now_jst: datetime) -> dict | None:
    """個別質問ページから質問本文・投稿日時・回答一覧・解決/採択有無を取得する。"""
    resp = session.get(url, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # 質問セクション候補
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
    asked_dt = parse_forum_datetime(date_el.get_text(" ", strip=True) if date_el else "", now_jst)

    # 回答セクション抽出（本文中の箇条書き<li>誤分割を防止しつつ回答ブロック単位で取得）
    raw_answers: list[str] = []
    is_accepted = False
    answered_dt = None

    answer_nodes = soup.select(
        ".answer_list > li, .qna_answer_list > li, .answer_item, .answer_box, "
        ".comment_list > li, .reply_list > li, .comment_item"
    )

    # 標準クラスで未検出時は answer_wrap 系をブロック単位でフォールバック取得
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
        if any(k in node_text for k in ("ベストアンサー", "採択", "解決済", "Selected", "Best")):
            is_accepted = True

        # 入れ子になった本文要素の重複抽出を防止しつつ複数回答ブロックに対応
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
            c_dt = parse_forum_datetime(c_date_el.get_text(" ", strip=True), now_jst)
            if c_dt and (answered_dt is None or c_dt > answered_dt):
                answered_dt = c_dt

    # 詳細ページ解析の診断ログ（質問または回答が0件なら候補クラスを出力）
    if not raw_question or not raw_answers:
        found_classes = sorted({
            c for tag in soup.select("[class]") for c in tag.get("class", [])
            if any(k in c.lower() for k in ("qna", "quest", "answ", "reply", "comm", "cont", "desc", "view"))
        })[:20]
        print(
            f"  [詳細診断] url={url} / 質問文字数={len(raw_question)} / 回答検出={len(raw_answers)}件 "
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


def format_qna_with_ai(client: OpenAI, detail: dict) -> dict | None:
    """質問と回答をAIへ渡し、有効判定とRAG向けの自己完結した要約JSONを生成する。"""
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
                {"role": "system", "content": AI_QNA_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
            ],
            response_format={"type": "json_object"},
        )
        parsed = json.loads((resp.choices[0].message.content or "").strip())
        if not parsed.get("is_valid_guide"):
            return None
        return parsed
    except Exception as e:
        print(f"  [AI整形エラー] {e}")
        return None


def main():
    parser = argparse.ArgumentParser(description="知識のオアシスから2年以内の回答付きQ&Aを収集")
    parser.add_argument("--max-pages", type=int, default=5, help="1回の実行で巡回する最大ページ数")
    parser.add_argument("--reset-backfill", action="store_true", help="1ページ目から2年分の再スキャンを行う")
    args = parser.parse_args()

    openai_api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not openai_api_key:
        print("⚠ OPENAI_API_KEY が未設定のため終了します。")
        return

    client = OpenAI(api_key=openai_api_key)
    session = requests.Session()
    session.headers.update(HEADERS)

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
    added_or_updated = 0

    print(f"収集開始: Page {start_page}〜{end_page} / 基準日: {cutoff_dt.strftime('%Y-%m-%d')} 以降")

    for page in range(start_page, end_page + 1):
        print(f"--- 一覧 Page {page} を取得中 ---")
        try:
            list_items = fetch_qna_list_page(session, page, now_jst)
        except Exception as e:
            print(f"[一覧取得エラー] Page {page}: {e}")
            break

        if not list_items:
            print("一覧からスレッドを検出できなかったため終了します。")
            break

        for item in list_items:
            qno = item["question_no"]
            posted_dt = item["posted_dt"]

            # 一覧時点で2年より古いと判明した場合は打ち切り
            if posted_dt and posted_dt < cutoff_dt:
                print(f"2年前の境界（{posted_dt.strftime('%Y-%m-%d')}）に到達したため巡回を終了します。")
                reached_2year_limit = True
                break

            # 一覧で確実に「回答0件」と判定できた場合のみスキップ
            if item["answer_count"] == 0:
                continue

            prev = known_topics.get(qno)
            if (
                prev
                and item["answer_count"] is not None
                and int(prev.get("answer_count", 0)) >= item["answer_count"]
            ):
                continue

            time.sleep(REQUEST_INTERVAL_SEC)
            try:
                detail = fetch_qna_detail(session, item["url"], now_jst)
            except Exception as e:
                print(f"  [詳細取得エラー] questionNo={qno}: {e}")
                continue

            if not detail or not detail["raw_answers"]:
                continue

            asked_dt = detail["asked_dt"] or posted_dt or now_jst
            if asked_dt < cutoff_dt:
                reached_2year_limit = True
                break

            if prev and int(prev.get("answer_count", 0)) >= len(detail["raw_answers"]):
                continue

            ai_res = format_qna_with_ai(client, detail)
            known_topics[qno] = {
                "answer_count": len(detail["raw_answers"]),
                "updated": now_jst.isoformat(),
            }

            if not ai_res:
                print(f"  [除外] questionNo={qno}（未解決・ノイズ判定）")
                continue

            rec_id = f"qna_{qno}"
            tags = []
            for t in ["Q&A", *[str(x) for x in (ai_res.get("tags") or [])]]:
                cleaned = t.lstrip("#").strip()
                if cleaned and f"#{cleaned}" not in tags:
                    tags.append(f"#{cleaned}")

            answered_iso = (detail["answered_dt"] or asked_dt).isoformat()
            record_map[rec_id] = {
                "id": rec_id,
                "question_no": qno,
                "source": "forum_qna",
                "category": "Q&A・攻略知識",
                "title": str(ai_res.get("title") or detail["raw_title"] or item["raw_title"]).strip(),
                "author": "知識のオアシス（自動収集）",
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
                "raw_question": detail["raw_question"],
                "raw_answers": detail["raw_answers"],
                "meta": {
                    "ai_processed": True,
                    "ai_model": OPENAI_MODEL,
                    "is_accepted_answer": detail["is_accepted"],
                },
                "hidden": False,
            }
            added_or_updated += 1
            print(f"  [保存] {rec_id}: {record_map[rec_id]['title']}")

        if reached_2year_limit:
            break

        state["next_backfill_page"] = page + 1
        time.sleep(REQUEST_INTERVAL_SEC)

    if reached_2year_limit:
        state["backfill_completed"] = True
        state["next_backfill_page"] = 1

    state["last_run_at"] = now_jst.isoformat()
    atomic_write_json(QNA_STATE_FILE, state)

    if added_or_updated > 0:
        merged = sorted(record_map.values(), key=lambda x: str(x.get("timestamp") or ""), reverse=True)
        atomic_write_json(QNA_DATA_FILE, merged)
        print(f"完了: {added_or_updated} 件を更新し、qna_data.json（合計 {len(merged)} 件）を保存しました。")
    else:
        print("新規または回答追加のあった有効Q&Aはありませんでした。")


if __name__ == "__main__":
    main()
