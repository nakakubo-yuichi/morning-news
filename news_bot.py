"""
毎朝のビジネスニュースをLINEに送るボット
- 経済2件・国際2件・日本企業1件 = 合計5件（見出し＋URL）
- 前日までに送った記事は送らない（sent_history.json に記録）
- 外部ライブラリ不要（Python標準ライブラリのみ）
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

JST = timezone(timedelta(hours=9))
HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sent_history.json")
HISTORY_MAX = 500  # 記録しておく送信済みURLの上限


def gnews_search(query: str) -> str:
    q = urllib.parse.quote(query)
    return f"https://news.google.com/rss/search?q={q}&hl=ja&gl=JP&ceid=JP:ja"


# ===== 設定（ここを変えれば内容を調整できます） =====
CATEGORIES = [
    {
        "name": "経済",
        "count": 2,
        "feeds": [
            "https://www3.nhk.or.jp/rss/news/cat5.xml",
            "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=ja&gl=JP&ceid=JP:ja",
            "https://news.yahoo.co.jp/rss/topics/business.xml",
        ],
    },
    {
        "name": "国際",
        "count": 2,
        "feeds": [
            "https://www3.nhk.or.jp/rss/news/cat6.xml",
            "https://news.google.com/rss/headlines/section/topic/WORLD?hl=ja&gl=JP&ceid=JP:ja",
            "https://news.yahoo.co.jp/rss/topics/world.xml",
        ],
    },
    {
        "name": "日本企業",
        "count": 1,
        "feeds": [
            gnews_search("(決算 OR 買収 OR 提携 OR 上場 OR 新社長 OR 業績) 日本企業 when:1d"),
            gnews_search("(トヨタ OR ソニー OR 日立 OR 三菱 OR ソフトバンク OR 任天堂 OR ファーストリテイリング) when:1d"),
        ],
    },
]

# 見出しにこれらの語が含まれる記事は除外（エンタメ・生活ネタなどビジネスと関係の薄いもの）
EXCLUDE_WORDS = [
    # 芸能・エンタメ
    "芸能", "俳優", "女優", "アイドル", "歌手", "タレント", "芸人", "声優",
    "ドラマ", "映画", "アニメ", "漫画", "マンガ", "番組", "紅白", "ライブ", "コンサート",
    "熱愛", "結婚", "離婚", "不倫", "交際", "破局",
    # スポーツ
    "野球", "サッカー", "大谷", "五輪", "W杯", "選手", "優勝", "試合", "ゴルフ", "競馬",
    # 生活・グルメ・話題もの
    "グルメ", "スイーツ", "ランチ", "レシピ", "コスメ", "ファッション", "コーデ",
    "人気の訳", "人気の理由", "話題に", "SNSで", "バズ", "反響", "復刻", "かわいい",
    "占い", "プレゼント", "PR",
]

# この媒体の記事は除外（Googleニュースの見出し末尾「 - 媒体名」で判定）
EXCLUDE_SOURCES = [
    "オリコン", "ORICON", "モデルプレス", "シネマトゥデイ", "映画.com", "コミックナタリー",
    "音楽ナタリー", "お笑いナタリー", "スポニチ", "日刊スポーツ", "サンスポ", "スポーツ報知",
    "デイリースポーツ", "東スポ", "女性自身", "週刊女性", "女性セブン", "FRIDAY", "Smart FLASH",
    "クランクイン", "ENCOUNT", "WEBザテレビジョン", "マイナビニュース", "まいどなニュース",
]

MAX_AGE_HOURS = 36  # これより古い記事は使わない
# =====================================================


def fetch(url: str) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (morning-news-bot)"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return res.read()
    except Exception as e:  # 1つのサイトが落ちていても続行する
        print(f"[WARN] 取得失敗: {url} ({e})", file=sys.stderr)
        return None


def parse_date(text: str | None):
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)  # RSS形式
    except Exception:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))  # Atom形式
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_feed(data: bytes) -> list[dict]:
    """RSS 2.0 / RDF / Atom のどれでも読めるようにする"""
    items = []
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return items

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        title = link = date = None
        for child in el:
            name = local(child.tag)
            if name == "title":
                title = (child.text or "").strip()
            elif name == "link":
                link = (child.text or "").strip() or child.attrib.get("href", "").strip()
            elif name in ("pubDate", "date", "published", "updated") and not date:
                date = child.text
        if title and link:
            items.append({"title": title, "url": link, "date": parse_date(date)})
    return items


def normalize_title(title: str) -> str:
    title = re.sub(r"\s+-\s+[^-]+$", "", title)  # Googleニュースの「 - 媒体名」を除く
    return re.sub(r"[\s　「」『』【】（）()、。・!！?？:：]", "", title)


def is_similar(a: str, b: str) -> bool:
    """同じ出来事を別の媒体が報じた記事を重複とみなす（簡易判定）"""
    a, b = normalize_title(a), normalize_title(b)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    grams = lambda s: {s[i:i + 2] for i in range(len(s) - 1)}
    ga, gb = grams(a), grams(b)
    return len(ga & gb) / max(1, min(len(ga), len(gb))) > 0.6


def load_history() -> list[str]:
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_history(urls: list[str]) -> None:
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(urls[-HISTORY_MAX:], f, ensure_ascii=False, indent=0)


def pick_news(now: datetime, history: list[str], fetcher=fetch) -> list[tuple[str, dict]]:
    sent = set(history)
    picked: list[tuple[str, dict]] = []
    leftovers: list[tuple[str, dict]] = []

    def ok(item):
        if item["url"] in sent:
            return False
        if any(w in item["title"] for w in EXCLUDE_WORDS):
            return False
        source = item["title"].rsplit(" - ", 1)[-1] if " - " in item["title"] else ""
        if any(s in source for s in EXCLUDE_SOURCES):
            return False
        if item["date"] and now - item["date"] > timedelta(hours=MAX_AGE_HOURS):
            return False
        if any(is_similar(item["title"], p["title"]) for _, p in picked):
            return False
        return True

    for cat in CATEGORIES:
        # 各配信元から新しい順に取り、配信元を交互に並べて偏りを防ぐ
        per_feed = []
        for url in cat["feeds"]:
            data = fetcher(url)
            items = parse_feed(data) if data else []
            items.sort(key=lambda x: x["date"] or now, reverse=True)
            per_feed.append(items)
        merged = []
        for i in range(max((len(x) for x in per_feed), default=0)):
            for items in per_feed:
                if i < len(items):
                    merged.append(items[i])

        n = 0
        for item in merged:
            if not ok(item):
                continue
            if n < cat["count"]:
                picked.append((cat["name"], item))
                n += 1
            else:
                leftovers.append((cat["name"], item))

    # どこかのカテゴリが足りなければ、他カテゴリの候補で5件に埋める
    total = sum(c["count"] for c in CATEGORIES)
    for name, item in leftovers:
        if len(picked) >= total:
            break
        if ok(item):
            picked.append((name, item))

    order = {c["name"]: i for i, c in enumerate(CATEGORIES)}
    picked.sort(key=lambda x: order[x[0]])
    return picked


def build_message(now: datetime, picked) -> str:
    youbi = "月火水木金土日"[now.weekday()]
    lines = [f"📰 {now.month}/{now.day}({youbi}) 朝のビジネスニュース"]
    current = None
    for i, (name, item) in enumerate(picked, 1):
        if name != current:
            lines.append(f"\n【{name}】")
            current = name
        lines.append(f"{i}. {item['title']}\n{item['url']}")
    return "\n".join(lines)


def send_line(text: str) -> None:
    token = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
    user_id = os.environ["LINE_USER_ID"]
    body = json.dumps({"to": user_id, "messages": [{"type": "text", "text": text[:5000]}]}).encode()
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/push",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as res:
        print(f"LINE送信: HTTP {res.status}")


def main() -> int:
    now = datetime.now(JST)
    history = load_history()
    picked = pick_news(now, history)
    if not picked:
        print("[ERROR] ニュースを1件も取得できませんでした", file=sys.stderr)
        return 1

    message = build_message(now, picked)
    print(message)

    if os.environ.get("DRY_RUN") == "1":
        print("\n(DRY_RUN のためLINEには送っていません)")
        return 0

    send_line(message)
    save_history(history + [item["url"] for _, item in picked])
    return 0


if __name__ == "__main__":
    sys.exit(main())
