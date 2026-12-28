#!/usr/bin/env python3
"""専門学校の広報担当と新卒採用担当に向けて、教育・進路・就職の記事を公開サイトの一覧から集める。

集めるのは「見出し・日付・URL・要約（サイトが一覧に出している範囲）・タグ」だけで、
記事本文は保存しない。本文は各サイトのリンク先で読む。

使い方:
    python3 collector/collect.py            # 収集して data/ と reports/ を更新
    python3 collector/collect.py --dry-run  # 取得結果を表示するだけ（ファイルは書かない）
    python3 collector/collect.py --dump-new DIR        # 今日の新着の本文を DIR に書き出す（要約を書くための下読み用。保存はしない）
    python3 collector/collect.py --apply-digests FILE  # {URL: 要約} のJSONを取り込み、今日のレポートを作り直す

外部ライブラリは使っていない（Python 3.9 以上の標準ライブラリのみ）。
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "articles.json"
REPORT_DIR = ROOT / "reports"
CLIENTS_FILE = Path(__file__).resolve().parent / "clients.json"

USER_AGENT = "Mozilla/5.0 (compatible; edu-news-collector/1.0)"
REQUEST_INTERVAL_SEC = 2.0  # 同じサイトに続けてアクセスしないよう間隔を空ける
TIMEOUT_SEC = 30
BACKFILL_DAYS = 90  # 収集元を初めて読んだ回は、これより古い記事をレポートに出さない
SUMMARY_FETCH_LIMIT = 60  # 概要を補うために記事ページを開く上限（1回の実行あたり）
SUMMARY_MAX_CHARS = 150
DIGEST_FETCH_LIMIT = 40  # 要約用に本文を書き出す上限（1回の実行あたり）
BODY_MAX_CHARS = 6000

# ---------------------------------------------------------------- 読み手と札
#
# 記事には、見出し・要約・タグに含まれる言葉から「札」を付ける。
# 読み手ごとに見たい札が違うので、レポートは読み手ごとに分けて並べる。

LABELS: dict[str, list[str]] = {
    # ① 専門学校の広報担当
    "専門学校": ["専門学校", "専修学校", "専門課程"],
    "大学・競合の動き": ["大学", "短大", "新設", "改組", "学部", "定員", "志願者", "学生募集DX"],
    "高校生の進路": ["高校生", "高3", "高2", "高1", "進路", "志望校", "進学", "保護者", "高校教員", "進路指導", "10代"],
    "募集・広報": ["学生募集", "生徒募集", "募集広報", "募集活動", "募集戦略", "募集力", "募集停止", "学校広報", "入試広報", "広報担当", "広報活動", "広報戦略", "オープンキャンパス", "出願", "志願", "入試", "資料請求", "パンフレット", "ダイレクトメール", "SNS発信", "SNS運用", "SNS広告", "Instagram", "ブランディング"],
    # ② 新卒採用担当
    "学生の意識・価値観": ["価値観", "学生の意識", "高校生の意識", "キャリア意識", "就職意識", "職業観", "仕事観", "Z世代", "若者", "本音", "考え方", "企業選び", "企業選択", "キャリア形成", "キャリア意向", "ライフスタイル"],
    "就職活動": ["就活", "就職", "新卒", "内定", "インターン", "卒業予定", "採用活動", "エントリー", "面接", "高卒"],
    "受けてきた教育": ["探究", "学習指導要領", "指導要領", "カリキュラム", "PBL", "アクティブラーニング", "初年次教育", "入学前教育", "学修成果", "キャリア教育", "職業理解", "実践的な教育", "実践教育", "産学連携", "資格", "リスキリング", "教育改革"],
    "育成・定着": ["育成", "定着", "早期離職", "離職", "内定者", "新入社員", "新人", "若手", "入社後", "入社半年", "研修", "エンゲージメント", "オンボーディング"],
    # 職種の区分（ホワイトカラー／ブルーカラー）と、AIで仕事が変わる話
    # 「教育現場」「環境整備」「事務局」に反応しないよう、短すぎる言葉は避けている
    "ブルーカラー・現場職": ["ブルーカラー", "現場職", "現場で働", "技能職", "技能者", "職人", "製造", "ものづくり", "工場", "建設", "建築", "施工", "整備士", "運輸", "物流", "ドライバー", "運転士", "電気工事", "エッセンシャルワーカー", "介護職", "技術職", "技能五輪", "技能検定"],
    "ホワイトカラー・事務職": ["ホワイトカラー", "事務職", "一般事務", "総合職", "営業職", "企画職", "オフィスワーク", "管理部門", "バックオフィス"],
    "AIと仕事の変化": ["生成AI", "AI", "ChatGPT", "自動化"],
    # 共通
    "調査データ": ["調査", "アンケート", "白書", "センサス", "動向", "推移", "実態"],
}

AUDIENCES: dict[str, dict] = {
    "①": {
        "name": "専門学校の広報担当向け",
        "point": "競合校・大学の動き、高校生が何を考えて進学先を選んでいるか、施策のヒント",
        "labels": {"専門学校": 4, "高校生の進路": 3, "募集・広報": 2, "大学・競合の動き": 1, "調査データ": 1},
        "needs_any": {"専門学校", "高校生の進路", "募集・広報", "大学・競合の動き"},
    },
    "②": {
        "name": "新卒採用担当向け",
        "point": "高校生・大学生がどう考えているか、どんな教育を受けてきたか、どう育成・定着させるか",
        "labels": {"学生の意識・価値観": 4, "就職活動": 3, "受けてきた教育": 3, "育成・定着": 2, "ブルーカラー・現場職": 2, "ホワイトカラー・事務職": 2, "AIと仕事の変化": 1, "高校生の進路": 1, "調査データ": 1},
        "needs_any": {"学生の意識・価値観", "就職活動", "受けてきた教育", "育成・定着", "ブルーカラー・現場職"},
    },
}


# ---------------------------------------------------------------- 取得まわり

_last_request_at = 0.0


def fetch_raw(url: str) -> tuple[bytes, str]:
    global _last_request_at
    wait = REQUEST_INTERVAL_SEC - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ja"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            return res.read(), res.headers.get_content_charset() or "utf-8"
    finally:
        _last_request_at = time.monotonic()


def fetch(url: str) -> str:
    data, charset = fetch_raw(url)
    return data.decode(charset, errors="replace")


def clean(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def first(pattern: str, text: str) -> str:
    m = re.search(pattern, text, re.S)
    return clean(m.group(1)) if m else ""


def wordpress(source: str, base: str, kinds: dict[str, str]) -> list[dict]:
    """WordPress の公開API（/wp-json/wp/v2/<種類>）から記事一覧を読む。"""
    items = []
    for kind, tag in kinds.items():
        data = json.loads(fetch(f"{base}/wp-json/wp/v2/{kind}?per_page=20&_fields=date,link,title,excerpt"))
        for p in data:
            items.append({
                "source": source,
                "url": p["link"],
                "title": clean(p["title"]["rendered"]),
                "date": p["date"][:10],
                "summary": clean(p.get("excerpt", {}).get("rendered", ""))[:300],
                "tags": [tag],
            })
    return items


# ---------------------------------------------------------------- サイトごとの取得

def collect_between() -> list[dict]:
    """進研アド「Between情報サイト」。トップと、専門学校・広報・調査のカテゴリ一覧を読む。"""
    pages = [
        "https://between.shinken-ad.co.jp/",
        "https://between.shinken-ad.co.jp/cat01/",              # ニュース
        "https://between.shinken-ad.co.jp/cat03/",              # 専門学校
        "https://between.shinken-ad.co.jp/keyword/keyword02/",  # #募集広報・広報
        "https://between.shinken-ad.co.jp/keyword/keyword10/",  # #マーケット調査
        "https://between.shinken-ad.co.jp/keyword/keyword18/",  # #キャリア支援
    ]
    items: dict[str, dict] = {}
    for page in pages:
        src = fetch(page)
        for m in re.finditer(r'<a href="(https://between\.shinken-ad\.co\.jp/detail/[^"]+)"[^>]*>(.*?)</a>', src, re.S):
            url, block = m.group(1), m.group(2)
            title = first(r'<p class="tlt">(.*?)</p>', block)
            if not title:
                continue
            ym = re.search(r'<p class="release">(\d{4})\.(\d{2})<span[^>]*>(\d{2})</span>', block)
            tags = [clean(t).lstrip("#").strip() for t in re.findall(r"<li>(.*?)</li>", block, re.S)]
            category = first(r'<p class="category">(.*?)</p>', block)
            items.setdefault(url, {
                "source": "Between（進研アド）",
                "url": url,
                "title": title,
                "date": f"{ym.group(1)}-{ym.group(2)}-{ym.group(3)}" if ym else "",
                "summary": first(r'<div class="copy">(.*?)</div>', block),
                "tags": [t for t in [category, *tags] if t],
            })
    return list(items.values())


def collect_recruit_souken() -> list[dict]:
    """リクルート進学総研。トップと、高校生調査・学校調査・募集広報・キャリア教育のテーマ一覧を読む。"""
    base = "https://souken.shingakunet.com"
    pages = {
        "/": "",
        "/research/cat/": "高校生に関する調査",
        "/research/cat-2/": "高校生と保護者に関する調査",
        "/research/cat-3/": "高等教育機関の調査",
        "/higher/theme-11/": "学生募集・OC",
        "/higher/theme-06/": "ブランディング・広報",
        "/higher/theme-13/": "就業力・キャリア教育",
        "/secondary/theme-06/": "教育・進路環境データ／文献",
    }
    pat = re.compile(r'<a[^>]+href="((?:https://souken\.shingakunet\.com)?/(higher|secondary|research|resource)/(\d{4})/(\d{2})/[^"#?]+\.html)"[^>]*>(.*?)</a>', re.S)
    items: dict[str, dict] = {}
    for path, theme in pages.items():
        src = fetch(base + path)
        for m in pat.finditer(src):
            url = m.group(1) if m.group(1).startswith("http") else base + m.group(1)
            title = clean(m.group(5))
            if not title or len(title) < 6:
                continue
            item = items.setdefault(url, {
                "source": "リクルート進学総研",
                "url": url,
                "title": title[:200],
                "date": f"{m.group(3)}-{m.group(4)}",  # 一覧には日まで出ないので年月まで
                "summary": "",
                "tags": [],
            })
            if theme and theme not in item["tags"]:
                item["tags"].append(theme)
    return list(items.values())


def collect_mynavi_souken() -> list[dict]:
    """マイナビ進学総合研究所（高校生の進学）。"""
    return wordpress("マイナビ進学総合研究所", "https://souken.shingaku.mynavi.jp",
                     {"research": "調査レポート", "column": "コラム", "posts": "お知らせ"})


def collect_mynavi_career() -> list[dict]:
    """マイナビキャリアリサーチLab（学生の就職意識・新卒採用）。"""
    return wordpress("マイナビキャリアリサーチLab", "https://career-research.mynavi.jp",
                     {"reserch": "調査データ", "report": "研究レポート", "column": "コラム"})


def collect_hrpro() -> list[dict]:
    """HR総研（人事向けの調査レポート。新卒学生の就職活動動向調査など）。"""
    src = fetch("https://www.hrpro.co.jp/research.php")
    items = []
    for m in re.finditer(r'<a href="(research_detail\.php\?r_no=\d+)">(.*?)</a>', src, re.S):
        block = m.group(2)
        h2 = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.S)
        title = clean(re.sub(r'<span class="new">.*?</span>', "", h2.group(1))) if h2 else ""
        if not title:
            continue
        sub = first(r"<h3>(.*?)</h3>", block)
        day = first(r'<p class="day">(.*?)</p>', block).replace("/", "-")
        items.append({
            "source": "HR総研",
            "url": "https://www.hrpro.co.jp/" + m.group(1),
            "title": title,
            "date": day,
            "summary": " ".join(x for x in [sub, first(r'<p class="text">(.*?)</p>', block)] if x)[:300],
            "tags": ["調査レポート"],
        })
    return items


PRTIMES_KEYWORDS = ["高卒採用", "高卒就職", "高校生の就職", "ブルーカラー", "現場職", "エッセンシャルワーカー"]
# プレスリリースは新商品や人事のお知らせも多いので、調査・データの発表らしい見出しだけ残す
PRTIMES_SURVEY = re.compile(r"調査|アンケート|実態|意識|レポート|白書|ランキング|[0-9０-９]+(?:\.[0-9]+)?[%％]|割|人に1人|データ|分析")


def collect_prtimes() -> list[dict]:
    """PR TIMES のキーワード別一覧。高卒採用・現場職など、他の収集元で少ない分野の調査発表を拾う。"""
    pat = re.compile(r'<h3 class="title-item[^"]*">\s*<a href="(/main/html/rd/p/[^"]+)"[^>]*>(.*?)</a>.*?'
                     r'<time datetime="(\d{4}-\d{2}-\d{2})[^"]*"[^>]*>.*?</time>\s*(?:<a [^>]*>(.*?)</a>)?', re.S)
    items: dict[str, dict] = {}
    for kw in PRTIMES_KEYWORDS:
        src = fetch("https://prtimes.jp/topics/keywords/" + urllib.parse.quote(kw))
        for m in pat.finditer(src):
            title = clean(m.group(2))
            if not PRTIMES_SURVEY.search(title):
                continue
            url = "https://prtimes.jp" + m.group(1)
            item = items.setdefault(url, {
                "source": "PR TIMES（調査発表）",
                "url": url,
                "title": title,
                "date": m.group(3),
                "summary": "",
                "tags": [t for t in [clean(m.group(4) or "")] if t],
            })
            if kw not in item["tags"]:
                item["tags"].append(kw)
    return list(items.values())


# 厚生労働省の新着は審議会の開催案内や採用情報が大半なので、若者の就職・定着や人手不足に関わるものだけ残す
MHLW_KEEP = re.compile(r"高校|高卒|中学|新規学卒|学卒|新卒|大学等卒業|就職内定|就職状況|離職状況|若者|若年|ユースエール|"
                       r"一般職業紹介|求人倍率|人材確保|人手不足|技能五輪|技能検定|職業訓練|ものづくり|外国人雇用|賃金構造")
MHLW_SKIP = re.compile(r"議事録|開催|資料|採用情報|募集情報|議事要旨|会議|部会|委員会|検討会|お知らせ$")


def collect_mhlw() -> list[dict]:
    """厚生労働省の新着情報（RSS）から、新卒・高卒の就職や若手の定着、人手不足に関わる発表だけ拾う。"""
    src = fetch("https://www.mhlw.go.jp/stf/news.rdf")
    items = []
    for block in re.findall(r"<item\b.*?</item>", src, re.S):
        unwrap = lambda tag: clean(re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(rf"<{tag}>(.*?)</{tag}>", block, re.S) or [None, ""])[1]))
        title, link = unwrap("title"), unwrap("link")
        if not title or not link or not MHLW_KEEP.search(title) or MHLW_SKIP.search(title):
            continue
        items.append({
            "source": "厚生労働省",
            "url": link,
            "title": title,
            "date": first(r"<dc:date>(\d{4}-\d{2}-\d{2})", block),
            "summary": "",
            "tags": ["報道発表"],
        })
    return items


SOURCES = {
    "Between（進研アド）": collect_between,
    "リクルート進学総研": collect_recruit_souken,
    "マイナビ進学総合研究所": collect_mynavi_souken,
    "マイナビキャリアリサーチLab": collect_mynavi_career,
    "HR総研": collect_hrpro,
    "PR TIMES（調査発表）": collect_prtimes,
    "厚生労働省": collect_mhlw,
}


# ---------------------------------------------------------------- 概要の補完
#
# 一覧に要約が出ないサイト（リクルート進学総研など）のために、新着記事だけページを開いて
# サイトが用意している概要（検索結果やSNSに出る説明文）を読む。無い場合は冒頭の段落を短く切って使う。

def page_summary(url: str) -> str:
    src = fetch(url)
    for tag in re.findall(r"<meta\b[^>]*>", src, re.I):
        attrs = dict((k.lower(), v) for k, v in re.findall(r'([\w:-]+)\s*=\s*"([^"]*)"', tag))
        key = attrs.get("property") or attrs.get("name") or ""
        text = clean(attrs.get("content", ""))
        if key.lower() in ("og:description", "description") and len(text) >= 20 and not text.startswith("このページは") and "のプレスリリース（" not in text:
            return shorten(text)
    body = re.sub(r"<(script|style|nav|header|footer|noscript)\b[^>]*>.*?</\1>", "", src, flags=re.S | re.I)
    for m in re.finditer(r"<p\b[^>]*>(.*?)</p>", body, re.S):
        text = clean(m.group(1))
        if len(text) > 40 and "JavaScript" not in text:
            return shorten(text)
    return ""


def shorten(text: str) -> str:
    return text if len(text) <= SUMMARY_MAX_CHARS else text[:SUMMARY_MAX_CHARS].rstrip() + "…"


def fill_summaries(items: list[dict]) -> None:
    targets = [i for i in items if len(i.get("summary", "")) < 20][:SUMMARY_FETCH_LIMIT]
    for i in targets:
        try:
            text = page_summary(i["url"])
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print(f"[概要なし] {i['url']}: {e}", file=sys.stderr)
            continue
        if text:
            i["summary"] = text
    if targets:
        print(f"[概要] {len(targets)}件のページを開いて概要を補完", file=sys.stderr)


# ---------------------------------------------------------------- 記事の要約
#
# 要約は Claude の定期実行が書く。スクリプトは新着の本文を一時フォルダに書き出し（リポジトリには入れない）、
# Claude がそれを読んで2〜3文の要約を作り、--apply-digests で取り込む。保存するのは要約だけで、本文は保存しない。

PDF_MAX_BYTES = 20_000_000


def pdf_to_text(data: bytes) -> str:
    """pdftotext（poppler-utils と日本語用の poppler-data）があれば文字にする。無ければ空。"""
    if not shutil.which("pdftotext"):
        return ""
    try:
        res = subprocess.run(["pdftotext", "-raw", "-", "-"], input=data, capture_output=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    text = " ".join(res.stdout.decode("utf-8", errors="replace").split())
    text = re.sub(r"(?<=[^\x00-\x7f]) (?=[^\x00-\x7f])", "", text)  # 誌面PDFの文字間の空白を詰める
    return text[:BODY_MAX_CHARS * 2]


def page_text(url: str) -> tuple[str, str]:
    """本文の文字と、本文がPDFで置かれている場合はそのPDFのURLを返す。"""
    src = fetch(url)
    host = re.match(r"https?://[^/]+", url).group(0)
    body = re.sub(r"<(script|style|nav|header|footer|aside|form|noscript)\b[^>]*>.*?</\1>", "", src, flags=re.S | re.I)
    m = re.search(r"<(article|main)\b[^>]*>(.*?)</\1>", body, re.S | re.I)
    if m:
        body = m.group(2)
    parts = [clean(x) for x in re.findall(r"<(?:p|li|h[1-4]|td|th|dd|dt)\b[^>]*>(.*?)</(?:p|li|h[1-4]|td|th|dd|dt)>", body, re.S | re.I)]
    text = "\n".join(x for x in parts if len(x) >= 8)[:BODY_MAX_CHARS]
    pdf = ""
    if len(text) < 800:  # 本文がPDFで置かれているページ（リクルート進学総研の誌面記事など）
        pdfs = [u for u in re.findall(r'href="([^"]+\.pdf)"', src) if u.startswith(host)]
        pdf = pdfs[0] if pdfs else ""
    return text, pdf


def dump_new(articles: dict[str, dict], today: str, out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    targets = [a for a in articles.values()
               if a.get("first_seen") == today and not a.get("backfill") and not a.get("digest")][:DIGEST_FETCH_LIMIT]
    index = []
    for n, a in enumerate(targets, 1):
        text, pdf, pdf_file = "", "", ""
        try:
            text, pdf = page_text(a["url"])
            if pdf:
                data, _ = fetch_raw(pdf)
                if data[:4] == b"%PDF":
                    body = pdf_to_text(data)
                    if len(body) > 300:
                        text += "\n[PDFの本文（縦書きは行の順が乱れることがある）]\n" + body
                    elif len(data) <= PDF_MAX_BYTES:  # 文字にできないときは、PDFそのものを読んでもらう
                        pdf_file = f"{n:02d}.pdf"
                        (out / pdf_file).write_bytes(data)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print(f"[本文なし] {a['url']}: {e}", file=sys.stderr)
        (out / f"{n:02d}.txt").write_text(f"{a['title']}\n{a['url']}\n\n{text}\n", encoding="utf-8")
        index.append({"file": f"{n:02d}.txt", "pdf": pdf_file, "url": a["url"], "title": a["title"], "chars": len(text)})
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(index)


# ---------------------------------------------------------------- 札と読み手

# 「大学」の言葉が、話し手の所属（〇〇大学の教授）や大学生への調査で当たらないよう、先に取り除く
NOT_UNIVERSITY_NEWS = re.compile(
    r"[^\s、。「」（）()]*大[学學][^、。「」（）()]{0,30}?(?:名誉教授|准教授|教授|助教|講師|研究員|研究所|研究科|氏)"
    r"|大学生|大学院生|(?:大学|学部)[1-4１-４・,、]+年生|大学卒業|大卒")


def label(item: dict) -> list[str]:
    text = " ".join([item["title"], item["summary"], item.get("digest", ""), *item["tags"]])
    names = []
    for name, words in LABELS.items():
        t = NOT_UNIVERSITY_NEWS.sub(" ", text) if name == "大学・競合の動き" else text
        if any(w in t for w in words):
            names.append(name)
    return names


# 見出しが中途採用・転職だけの記事は、新卒採用担当（②）には出さない。
# 新卒・学生・就活なども見出しにあれば「両方を扱う記事」として②に残す。
MID_CAREER = re.compile(r"中途|転職")
NEW_GRAD = re.compile(r"新卒|学生|卒|内定|インターン|就活|若手|新入社員")


def audiences(item: dict) -> list[str]:
    keys = [key for key, a in AUDIENCES.items() if a["needs_any"] & set(item["labels"])]
    if "②" in keys and MID_CAREER.search(item["title"]) and not NEW_GRAD.search(item["title"]):
        keys.remove("②")
    return keys


def load_clients() -> list[dict]:
    if not CLIENTS_FILE.exists():
        return []
    return json.loads(CLIENTS_FILE.read_text(encoding="utf-8")).get("clients", [])


def client_hits(item: dict, c: dict) -> list[str]:
    """このクライアントに出す理由（合った言葉・札）。出さない記事は空のリスト。"""
    if not set(c.get("base", [])) & set(item["audiences"]):
        return []
    if any(w in item["title"] for w in c.get("exclude", [])):
        return []
    # クライアントの言葉は見出し・サイトの概要・タグだけで見る（要約は文が長く、ついでに出た言葉で誤って当たるため）
    text = " ".join([item["title"], item["summary"], *item["tags"]])
    hits = [w for w in c.get("words", []) if w in text] + [l for l in c.get("labels", []) if l in item["labels"]]
    if not c.get("words") and not c.get("labels"):
        return ["（条件なし）"]
    return hits


def clients_for(item: dict, clients: list[dict]) -> list[str]:
    return [c["name"] for c in clients if client_hits(item, c)]


def client_score(item: dict, c: dict) -> tuple:
    return (len(client_hits(item, c)), max([score(item, k) for k in c.get("base", []) if k in AUDIENCES] or [0]), item["date"])


def score(item: dict, key: str) -> int:
    weights = AUDIENCES[key]["labels"]
    return sum(weights.get(l, 0) for l in item["labels"])


# ---------------------------------------------------------------- 保存とレポート

def load() -> dict[str, dict]:
    if DATA_FILE.exists():
        return {a["url"]: a for a in json.loads(DATA_FILE.read_text(encoding="utf-8"))}
    return {}


def save(articles: dict[str, dict]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(articles.values(), key=lambda a: (a["date"], a["url"]), reverse=True)
    DATA_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def bullet(i: dict, key: str | None) -> list[str]:
    shown = [l for l in i["labels"] if key is None or l in AUDIENCES[key]["labels"]]
    out = [f"- **[{i['title']}]({i['url']})**",
           f"  - {i['date']}・{i['source']} " + " ".join(f"`{l}`" for l in shown)]
    if i.get("digest"):
        out.append(f"  - 要約: {i['digest']}")
    elif i["summary"]:
        out.append(f"  - {shorten(i['summary'])}")
    return out


def write_report(items: list[dict], errors: list[str], today: str, total: int) -> Path:
    """その日に初めて見つけた記事を、読み手ごとに並べる。同じ日に何度実行しても1つのファイルにまとまる。"""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# 教育・進路・就職 情報収集レポート（{today}）", "",
             f"- 新着: **{len(items)}件**（蓄積 {total}件）",
             "- 収集元: " + " / ".join(SOURCES)]
    if errors:
        lines.append("- 取得できなかった収集元: " + " / ".join(errors))
    lines.append("")

    for key, a in AUDIENCES.items():
        group = [i for i in items if key in i["audiences"]]
        lines += [f"## {key} {a['name']}（{len(group)}件）", "", f"見るポイント: {a['point']}", ""]
        for i in sorted(group, key=lambda x: (score(x, key), x["date"]), reverse=True):
            lines += bullet(i, key)
        if not group:
            lines.append("今回は該当する新着がありませんでした。")
        lines.append("")

    clients = load_clients()
    if clients:
        lines += ["## クライアント別", ""]
        for c in clients:
            lines += client_section(items, c, "###")
        write_client_reports(items, clients, today)

    others = [i for i in items if not i["audiences"]]
    if others:
        lines += [f"## その他の新着（{len(others)}件）", ""]
        for i in sorted(others, key=lambda x: x["date"], reverse=True):
            lines += bullet(i, None)
        lines.append("")

    text = "\n".join(lines)
    path = REPORT_DIR / f"{today}.md"
    path.write_text(text, encoding="utf-8")
    (REPORT_DIR / "latest.md").write_text(text, encoding="utf-8")
    return path


def client_section(items: list[dict], c: dict, h: str) -> list[str]:
    group = sorted((i for i in items if client_hits(i, c)), key=lambda x: client_score(x, c), reverse=True)
    lines = [f"{h} {c['name']}（{len(group)}件）", "", f"ペルソナ: {c.get('persona', '')}", ""]
    for i in group:
        lines += bullet(i, None)
        lines.append("  - 合った理由: " + "、".join(client_hits(i, c)))
    if not group:
        lines.append("今回は該当する新着がありませんでした。")
    lines.append("")
    return lines


def write_client_reports(items: list[dict], clients: list[dict], today: str) -> None:
    """クライアントごとに reports/clients/<id>/ にも単独のファイルを書く（そのまま渡せるように）。"""
    for c in clients:
        d = REPORT_DIR / "clients" / c["id"]
        d.mkdir(parents=True, exist_ok=True)
        text = "\n".join([f"# {c['name']} 向け 情報収集レポート（{today}）", "", *client_section(items, c, "##")])
        (d / f"{today}.md").write_text(text, encoding="utf-8")
        (d / "latest.md").write_text(text, encoding="utf-8")


def write_status(now: datetime, counts: dict[str, int], errors: list[str], new: int, total: int) -> None:
    """毎回の実行結果を reports/last_run.md に残す（新着の有無に関係なく上書き）。"""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# 最終実行: {now.strftime('%Y-%m-%d %H:%M')}（日本時間）", "",
             f"- 新着 {new}件／蓄積 {total}件", ""]
    for name in SOURCES:
        mark = "取得できず" if name in errors else f"{counts.get(name, 0)}件"
        lines.append(f"- {name}: {mark}")
    (REPORT_DIR / "last_run.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def failed_sources() -> list[str]:
    """最後の実行で取れなかった収集元（reports/last_run.md から読む）。"""
    path = REPORT_DIR / "last_run.md"
    if not path.exists():
        return []
    return re.findall(r"^- (.+?): 取得できず$", path.read_text(encoding="utf-8"), re.M)


def apply_digests(articles: dict[str, dict], today: str, file: Path) -> int:
    digests = json.loads(file.read_text(encoding="utf-8"))
    n = 0
    for url, text in digests.items():
        if url in articles and text.strip():
            articles[url]["digest"] = " ".join(text.split())
            n += 1
    clients = load_clients()
    for a in articles.values():  # 要約で札が増えることがある
        a["labels"] = label(a)
        a["audiences"] = audiences(a)
        a["clients"] = clients_for(a, clients)
    save(articles)
    todays = [a for a in articles.values() if a.get("first_seen") == today and not a.get("backfill")]
    if todays:
        write_report(todays, failed_sources(), today, len(articles))
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="ファイルを書かずに結果を表示する")
    ap.add_argument("--dump-new", metavar="DIR", help="今日の新着の本文を DIR に書き出す（要約の下読み用）")
    ap.add_argument("--apply-digests", metavar="FILE", help="{URL: 要約} のJSONを取り込み、今日のレポートを作り直す")
    ap.add_argument("--date", help="対象の日付 YYYY-MM-DD（既定は今日。--dump-new／--apply-digests 用）")
    args = ap.parse_args()

    now = datetime.now(JST)
    today = args.date or now.strftime("%Y-%m-%d")
    if args.dump_new:
        n = dump_new(load(), today, Path(args.dump_new))
        print(f"本文を書き出した記事: {n}件 → {args.dump_new}", file=sys.stderr)
        return 0
    if args.apply_digests:
        n = apply_digests(load(), today, Path(args.apply_digests))
        print(f"要約を取り込んだ記事: {n}件", file=sys.stderr)
        return 0
    since = (now - timedelta(days=BACKFILL_DAYS)).strftime("%Y-%m")
    articles = load()
    known_sources = {a["source"] for a in articles.values()}
    new_items, errors, counts = [], [], {}

    for name, collector in SOURCES.items():
        try:
            got = collector()
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, AttributeError) as e:
            print(f"[失敗] {name}: {e}", file=sys.stderr)
            errors.append(name)
            continue
        print(f"[取得] {name}: {len(got)}件", file=sys.stderr)
        counts[name] = len(got)
        if not got:  # 0件はサイトの作りが変わった可能性が高い
            errors.append(name)
        first_time = name not in known_sources
        for item in got:
            old = articles.get(item["url"])
            if old:
                old["tags"] = sorted(set(old["tags"]) | set(item["tags"]))
                continue
            item["first_seen"] = today
            item["labels"] = label(item)
            # 初めて読む収集元の過去記事は「新着」扱いにしない（直近・札付きだけ出す）
            if first_time and (not item["labels"] or item["date"] < since):
                item["backfill"] = True
            articles[item["url"]] = item
            new_items.append(item)

    if len(errors) == len(SOURCES):
        print("すべての収集元で取得に失敗しました。", file=sys.stderr)
        return 1

    # 札の決め方を変えたときにも合わせられるよう、毎回すべて付け直す
    clients = load_clients()
    for a in articles.values():
        a["labels"] = label(a)
        a["audiences"] = audiences(a)
        a["clients"] = clients_for(a, clients)

    if args.dry_run:
        for i in sorted(new_items, key=lambda x: x["date"], reverse=True):
            print(f"{i['date']}\t{i['source']}\t{''.join(i['audiences']) or '-'}\t{','.join(i['labels'])}\t{i['title']}")
        return 0

    todays = [a for a in articles.values() if a.get("first_seen") == today and not a.get("backfill")]
    fill_summaries(todays)
    for a in todays:  # 補った概要で札が増えることがある
        a["labels"] = label(a)
        a["audiences"] = audiences(a)
        a["clients"] = clients_for(a, clients)
    save(articles)
    write_status(now, counts, errors, len(new_items), len(articles))
    if todays:
        path = write_report(todays, errors, today, len(articles))
        print(f"新着 {len(new_items)}件 → {path.relative_to(ROOT)}", file=sys.stderr)
    else:
        # 新着がない日は latest.md を書き換えない（前回の新着一覧を残す）
        print("新着 0件（レポートは更新しない）", file=sys.stderr)
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
