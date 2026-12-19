#!/usr/bin/env python3
"""週刊 海外バズ実況ランキング: データ収集 → index.html の DATA 部分を更新する。

準備:
  pip install requests anthropic          # anthropic は任意(日本語要約用)
  export YOUTUBE_API_KEY=...              # 必須 (Google Cloud で YouTube Data API v3 を有効化)
  export ANTHROPIC_API_KEY=...            # 任意。無ければ要約はタイトルのまま
実行:
  python weekly_ranking.py                # 同じフォルダの index.html を書き換える
毎週の自動実行: GitHub Actions の cron か、crontab (0 9 * * MON) で。
"""
import json, os, re, sys, datetime as dt
import requests

YT = "https://www.googleapis.com/youtube/v3"
REGIONS = ["US", "GB", "CA", "AU", "DE", "BR"]       # 海外の「急上昇」を見る国
SUBREDDITS = ["LivestreamFail", "Twitch"]            # 話題性の先行指標
HTML = os.path.join(os.path.dirname(__file__), "index.html")
UA = {"User-Agent": "weekly-clip-ranking/0.1"}
TS = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")


def load_env():
    """同じフォルダの .env から KEY=VALUE を読み込む(既存の環境変数を優先)。"""
    p = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.exists(p):
        return
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if v.strip():
                os.environ.setdefault(k.strip(), v.strip())


def fetch_youtube(key):
    """各国のゲーム急上昇(categoryId=20)を取得。1リクエスト=1クォータで安い。"""
    items, seen = [], set()
    for region in REGIONS:
        r = requests.get(f"{YT}/videos", params={
            "part": "snippet,statistics", "chart": "mostPopular", "videoCategoryId": "20",
            "regionCode": region, "maxResults": 25, "key": key}, timeout=20)
        r.raise_for_status()
        for v in r.json().get("items", []):
            if v["id"] in seen:
                continue
            seen.add(v["id"])
            s, sn = v["statistics"], v["snippet"]
            items.append({
                "id": v["id"], "title": sn["title"], "ch": sn["channelTitle"],
                "channel_id": sn["channelId"], "plat": "YouTube",
                "url": f"https://www.youtube.com/watch?v={v['id']}",
                "views": int(s.get("viewCount", 0)), "likes": int(s.get("likeCount", 0)),
                "comments": int(s.get("commentCount", 0)),
                "topic": int(s.get("commentCount", 0)),
            })
    # チャンネル登録者数 → バズ度の正規化に使う
    ids = list({i["channel_id"] for i in items})
    subs = {}
    for k in range(0, len(ids), 50):
        r = requests.get(f"{YT}/channels", params={
            "part": "statistics", "id": ",".join(ids[k:k + 50]), "key": key}, timeout=20)
        r.raise_for_status()
        for c in r.json().get("items", []):
            subs[c["id"]] = int(c["statistics"].get("subscriberCount", 0))
    for i in items:
        i["subs"] = subs.get(i["channel_id"], 0)
    return items


def fetch_reddit():
    """週間トップ投稿。YouTube/Twitchへのリンク投稿だけ拾う(話題性=投票数)。"""
    items = []
    for sub in SUBREDDITS:
        r = requests.get(f"https://www.reddit.com/r/{sub}/top.json?t=week&limit=50",
                         headers=UA, timeout=20)
        if r.status_code != 200:
            print(f"[warn] reddit {sub}: {r.status_code}", file=sys.stderr)
            continue
        for p in r.json()["data"]["children"]:
            d = p["data"]
            u = d.get("url", "")
            plat = "Twitch" if "twitch.tv" in u else "YouTube" if re.search(r"youtu\.?be", u) else None
            if not plat:
                continue
            items.append({
                "id": d["id"], "title": d["title"], "ch": f"r/{sub}", "plat": "Reddit",
                "url": u, "views": d["score"] * 20,      # 再生数は不明なので投票数からの概算
                "subs": 50000, "likes": d["score"], "comments": d["num_comments"],
                "topic": d["score"],
            })
    return items


def enrich_with_llm(items):
    """日本語タイトル・おすすめ理由・切り抜き適性(0-1)をClaudeに付けてもらう。"""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        for i in items:
            i.update(fit=0.5, reason="(要約なし: ANTHROPIC_API_KEY 未設定)")
        return
    import anthropic
    client = anthropic.Anthropic()
    for i in items:
        prompt = (
            "海外ゲーム実況動画の切り抜き候補を評価してください。JSONのみ返答。\n"
            f"タイトル: {i['title']}\nチャンネル: {i['ch']}\n"
            '{"title_ja":"自然な日本語タイトル","reason":"切り抜きに向く/向かない理由を60字以内",'
            '"fit":0〜1(言語依存が低く1〜3分で完結するほど高い)}')
        try:
            m = client.messages.create(model="claude-sonnet-4-5", max_tokens=400,
                                       messages=[{"role": "user", "content": prompt}])
            j = json.loads(re.search(r"\{.*\}", m.content[0].text, re.S).group())
            i.update(title=j["title_ja"], reason=j["reason"], fit=float(j["fit"]))
        except Exception as e:                                   # 失敗しても全体は止めない
            print(f"[warn] llm {i['id']}: {e}", file=sys.stderr)
            i.update(fit=0.5, reason="(要約に失敗)")


def yt_id(url):
    m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url or "")
    return m.group(1) if m else None


def fmt_t(sec):
    h, r = divmod(int(sec), 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def detect_highlights(items, key, window=30):
    """人気コメントに書かれた時刻(例: 12:34)を集計し、最も言及が集中する区間を切り抜き候補にする。
    公式APIのcommentThreadsだけを使うので、動画のダウンロードや規約違反のスクレイピングは不要。"""
    for i in items:
        i.setdefault("ts", "未解析")
        i.setdefault("t0", 0)
        vid = i["id"] if i["plat"] == "YouTube" else yt_id(i.get("url"))
        if not vid:
            continue
        try:
            r = requests.get(f"{YT}/commentThreads", params={
                "part": "snippet", "videoId": vid, "order": "relevance",
                "maxResults": 100, "textFormat": "plainText", "key": key}, timeout=20)
            if r.status_code != 200:       # コメント無効の動画など
                continue
            votes = {}
            for th in r.json().get("items", []):
                sn = th["snippet"]["topLevelComment"]["snippet"]
                w = 1 + sn.get("likeCount", 0) ** 0.5       # いいねの多いコメントほど重く
                for h, m, s in TS.findall(sn.get("textDisplay", "")):
                    b = (int(h or 0) * 3600 + int(m) * 60 + int(s)) // window * window
                    votes[b] = votes.get(b, 0) + w
            if not votes:
                i["ts"] = "コメントに時刻の言及なし"
                continue
            best = max(votes, key=lambda b: votes[b] + votes.get(b + window, 0))
            start = max(best - 5, 0)
            i["t0"], i["ts"] = start, f"{fmt_t(start)}〜{fmt_t(best + 2 * window)}"
        except Exception as e:
            print(f"[warn] comments {vid}: {e}", file=sys.stderr)


def preselect(items, n=30):
    """LLMコストを抑えるため、軽いスコアで上位だけ先に絞る。"""
    for i in items:
        i["_pre"] = i["views"] / max(i["subs"], 1000) + (i["likes"] + 2 * i["comments"]) / max(i["views"], 1) * 10
    return sorted(items, key=lambda x: x["_pre"], reverse=True)[:n]


def write_html(items, top_n=10):
    today = dt.date.today()
    period = f"{(today - dt.timedelta(days=6)).strftime('%m/%d')}〜{today.strftime('%m/%d')}"
    out = []
    for i in items[:top_n]:
        out.append({k: i[k] for k in ("title", "ch", "plat", "views", "subs", "likes", "comments",
                                       "topic", "fit", "ts", "t0", "reason", "url")} | {"ok": False})
        # ok(切り抜きガイドライン許可)は自動判定できないため、許可済みチャンネルを allowlist.txt で管理
    allow = set()
    p = os.path.join(os.path.dirname(__file__), "allowlist.txt")
    if os.path.exists(p):
        allow = {l.strip() for l in open(p, encoding="utf-8") if l.strip()}
    for o in out:
        o["ok"] = o["ch"] in allow
    block = ("/*DATA_START*/\nconst META = " + json.dumps({"period": period}, ensure_ascii=False) +
             ";\nconst DATA = " + json.dumps(out, ensure_ascii=False, indent=1) + ";\n/*DATA_END*/")
    html = open(HTML, encoding="utf-8").read()
    html = re.sub(r"/\*DATA_START\*/.*?/\*DATA_END\*/", lambda _: block, html, flags=re.S)
    html = html.replace('<span class="badge">サンプルデータ</span>', '<span class="badge">実データ</span>')
    open(HTML, "w", encoding="utf-8").write(html)
    print(f"updated {HTML} ({len(out)} items, {period})")


def main():
    load_env()
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        sys.exit("YOUTUBE_API_KEY を設定してください")
    items = fetch_youtube(key) + fetch_reddit()
    items = preselect(items)
    detect_highlights(items, key)
    enrich_with_llm(items)
    items.sort(key=lambda x: x["_pre"] * (0.5 + x["fit"]), reverse=True)
    write_html(items)


if __name__ == "__main__":
    main()
