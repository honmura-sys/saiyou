#!/usr/bin/env python3
"""専門学校の広報・高校生の進路に関する記事を、公開サイトの一覧ページから集める。

集めるのは「見出し・日付・URL・要約（サイトが一覧に出している範囲）・タグ」だけで、
記事本文は保存しない。本文は各サイトのリンク先で読む。

使い方:
    python3 collector/collect.py            # 収集して data/ と reports/ を更新
    python3 collector/collect.py --dry-run  # 取得結果を表示するだけ（ファイルは書かない）

外部ライブラリは使っていない（Python 3.9 以上の標準ライブラリのみ）。
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "articles.json"
REPORT_DIR = ROOT / "reports"

USER_AGENT = "Mozilla/5.0 (compatible; edu-news-collector/1.0)"
REQUEST_INTERVAL_SEC = 2.0  # 同じサイトに続けてアクセスしないよう間隔を空ける
TIMEOUT_SEC = 30

# 記事に付ける「注目ラベル」。見出し・要約・タグにどれか1語でも入っていれば付く。
LABELS: dict[str, list[str]] = {
    "専門学校": ["専門学校", "専修学校", "専門課程"],
    "高校生の進路": ["高校生", "高3", "高2", "高1", "進路", "志望校", "進学", "保護者", "高校教員", "進路指導"],
    "募集・広報": ["募集", "広報", "オープンキャンパス", "OC", "出願", "志願", "入試", "資料請求", "パンフレット", "SNS", "Instagram"],
    "調査データ": ["調査", "アンケート", "データ", "白書", "センサス", "動向", "推移", "実態"],
}


# ---------------------------------------------------------------- 取得まわり

_last_request_at = 0.0


def fetch(url: str) -> str:
    global _last_request_at
    wait = REQUEST_INTERVAL_SEC - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ja"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            charset = res.headers.get_content_charset() or "utf-8"
            return res.read().decode(charset, errors="replace")
    finally:
        _last_request_at = time.monotonic()


def clean(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def first(pattern: str, text: str) -> str:
    m = re.search(pattern, text, re.S)
    return clean(m.group(1)) if m else ""


# ---------------------------------------------------------------- サイトごとの取得

def collect_between() -> list[dict]:
    """進研アド「Between情報サイト」。トップと、専門学校・広報・調査のカテゴリ一覧を読む。"""
    pages = [
        "https://between.shinken-ad.co.jp/",
        "https://between.shinken-ad.co.jp/cat01/",            # ニュース
        "https://between.shinken-ad.co.jp/cat03/",            # 専門学校
        "https://between.shinken-ad.co.jp/keyword/keyword02/",  # #募集広報・広報
        "https://between.shinken-ad.co.jp/keyword/keyword10/",  # #マーケット調査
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
            date = f"{ym.group(1)}-{ym.group(2)}-{ym.group(3)}" if ym else ""
            tags = [clean(t).lstrip("#").strip() for t in re.findall(r"<li>(.*?)</li>", block, re.S)]
            category = first(r'<p class="category">(.*?)</p>', block)
            items.setdefault(url, {
                "source": "Between（進研アド）",
                "url": url,
                "title": title,
                "date": date,
                "summary": first(r'<div class="copy">(.*?)</div>', block),
                "tags": [t for t in [category, *tags] if t],
            })
    return list(items.values())


def collect_recruit_souken() -> list[dict]:
    """リクルート進学総研。トップと、高校生調査・専門学校調査・募集広報のテーマ一覧を読む。"""
    base = "https://souken.shingakunet.com"
    pages = {
        "/": "",
        "/research/cat/": "高校生に関する調査",
        "/research/cat-2/": "高校生と保護者に関する調査",
        "/research/cat-3/": "高等教育機関の調査",
        "/higher/theme-11/": "学生募集・OC",
        "/higher/theme-06/": "ブランディング・広報",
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
    """マイナビ進学総合研究所。WordPress の公開API（記事一覧のJSON）を読む。"""
    base = "https://souken.shingaku.mynavi.jp/wp-json/wp/v2/"
    kinds = {"research": "調査レポート", "column": "コラム", "posts": "お知らせ"}
    items = []
    for kind, label in kinds.items():
        data = json.loads(fetch(f"{base}{kind}?per_page=20&_fields=date,link,title,excerpt"))
        for p in data:
            items.append({
                "source": "マイナビ進学総合研究所",
                "url": p["link"],
                "title": clean(p["title"]["rendered"]),
                "date": p["date"][:10],
                "summary": clean(p.get("excerpt", {}).get("rendered", ""))[:300],
                "tags": [label],
            })
    return items


SOURCES = {
    "Between（進研アド）": collect_between,
    "リクルート進学総研": collect_recruit_souken,
    "マイナビ進学総合研究所": collect_mynavi_souken,
}


# ---------------------------------------------------------------- 保存とレポート

def label(item: dict) -> list[str]:
    text = " ".join([item["title"], item["summary"], *item["tags"]])
    return [name for name, words in LABELS.items() if any(w in text for w in words)]


def load() -> dict[str, dict]:
    if DATA_FILE.exists():
        return {a["url"]: a for a in json.loads(DATA_FILE.read_text(encoding="utf-8"))}
    return {}


def save(articles: dict[str, dict]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(articles.values(), key=lambda a: (a["date"], a["url"]), reverse=True)
    DATA_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def priority(item: dict) -> int:
    """専門学校 × 高校生 × 広報 が重なるほど上に出す。"""
    weights = {"専門学校": 4, "高校生の進路": 3, "募集・広報": 2, "調査データ": 1}
    return sum(weights[l] for l in item["labels"])


def write_report(new_items: list[dict], errors: list[str], today: str, total: int) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# 専門学校広報・高校生の進路 情報収集レポート（{today}）", ""]
    lines.append(f"- 新着: **{len(new_items)}件**（蓄積 {total}件）")
    lines.append("- 収集元: " + " / ".join(SOURCES))
    if errors:
        lines.append("- 取得できなかった収集元: " + " / ".join(errors))
    lines.append("")

    focus = [i for i in new_items if "専門学校" in i["labels"] or "高校生の進路" in i["labels"]]
    others = [i for i in new_items if i not in focus]
    for heading, group in (("注目（専門学校・高校生の進路）", focus), ("その他の新着", others)):
        if not group:
            continue
        lines += [f"## {heading}", ""]
        for i in sorted(group, key=lambda x: (priority(x), x["date"]), reverse=True):
            badges = " ".join(f"`{l}`" for l in i["labels"])
            lines.append(f"- **[{i['title']}]({i['url']})**")
            lines.append(f"  - {i['date']}・{i['source']} {badges}")
            if i["summary"]:
                lines.append(f"  - {i['summary'][:160]}")
        lines.append("")
    if not new_items:
        lines += ["今回は新着がありませんでした。", ""]

    text = "\n".join(lines)
    path = REPORT_DIR / f"{today}.md"
    n = 2
    while path.exists():  # 同じ日に2回目以降の新着があっても、前の回を消さない
        path = REPORT_DIR / f"{today}_{n}.md"
        n += 1
    path.write_text(text, encoding="utf-8")
    (REPORT_DIR / "latest.md").write_text(text, encoding="utf-8")
    return path


def write_status(now: datetime, counts: dict[str, int], errors: list[str], new: int, total: int) -> None:
    """毎回の実行結果を reports/last_run.md に残す（新着の有無に関係なく上書き）。"""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    lines = [f"# 最終実行: {now.strftime('%Y-%m-%d %H:%M')}（日本時間）", "",
             f"- 新着 {new}件／蓄積 {total}件", ""]
    for name in SOURCES:
        mark = "取得できず" if name in errors else f"{counts.get(name, 0)}件"
        lines.append(f"- {name}: {mark}")
    (REPORT_DIR / "last_run.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="ファイルを書かずに結果を表示する")
    args = ap.parse_args()

    now = datetime.now(JST)
    today = now.strftime("%Y-%m-%d")
    articles = load()
    first_run = not articles
    new_items, errors, counts = [], [], {}

    for name, collector in SOURCES.items():
        try:
            got = collector()
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
            print(f"[失敗] {name}: {e}", file=sys.stderr)
            errors.append(name)
            continue
        print(f"[取得] {name}: {len(got)}件", file=sys.stderr)
        counts[name] = len(got)
        if not got:  # 0件はサイトの作りが変わった可能性が高い
            errors.append(name)
        for item in got:
            item["labels"] = label(item)
            old = articles.get(item["url"])
            if old:
                old["tags"] = sorted(set(old["tags"]) | set(item["tags"]))
                old["labels"] = label(old)
                continue
            item["first_seen"] = today
            articles[item["url"]] = item
            new_items.append(item)

    if len(errors) == len(SOURCES):
        print("すべての収集元で取得に失敗しました。", file=sys.stderr)
        return 1

    if args.dry_run:
        for i in sorted(new_items, key=priority, reverse=True):
            print(f"{i['date']}\t{i['source']}\t{','.join(i['labels'])}\t{i['title']}")
        return 0

    save(articles)
    # 初回は過去記事がすべて「新着」になるので、直近90日の注目ラベル付きに絞ってレポートする
    if first_run:
        since = (now - timedelta(days=90)).strftime("%Y-%m")
        report_items = [i for i in new_items if i["labels"] and i["date"] >= since]
    else:
        report_items = new_items
    write_status(now, counts, errors, len(new_items), len(articles))
    if report_items:
        path = write_report(report_items, errors, today, len(articles))
        print(f"新着 {len(new_items)}件 → {path.relative_to(ROOT)}", file=sys.stderr)
    else:
        # 新着がない回は latest.md を書き換えない（前回の新着一覧を残す）
        print("新着 0件（レポートは更新しない）", file=sys.stderr)
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
