# -*- coding: utf-8 -*-
"""
零配额挖掘器（扩量 + 精准）

和现有 search_and_verify 完全独立，不改任何老代码：
  L1 召回（0 API 配额）：抓 YouTube 搜索页 —— 频道页(白送订阅数) + 视频-最新 + 视频-相关
  L2 体检（0 API 配额）：频道 RSS —— 最近15条标题 / 最后更新 / 播放量
  L3 闸门（0 API 配额）：订阅区间 + 活跃天数 + 逐条标题谚文占比 + 店铺号特征词
  L4（可选）：百炼 flash 判「达人 or 店铺」，只送标题，一次 30 个频道

产出 → 直接粘贴进「📥 批量导入」，由现有流程做 verify + AI + 入库。

用法：
    python3 discovery.py --words "운동화,네일,남성 의류"
    python3 discovery.py --words "운동화" --variants "스니커즈,러닝화" --out out/
"""
import argparse
import concurrent.futures as cf
import csv
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import requests

UA = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
}
SP_CHANNEL = "EgIQAg%3D%3D"   # 只看频道
SP_DATE = "CAI%3D"            # 按上传时间排序
RSS_URL = "https://www.youtube.com/feeds/videos.xml"
PAGE_URL = "https://www.youtube.com/results"
CID_RE = re.compile(r'"(?:channelId|browseId)":"(UC[\w\-]{22})"')
HAN = re.compile(r"[가-힣]")
LAT = re.compile(r"[A-Za-z]")
KO_UNITS = {"천": 1e3, "만": 1e4, "억": 1e8}

# 店铺号/直播卖货号特征：命中即标记（不是达人，不值得花配额去 verify）
SHOP_WORDS = [
    "쇼핑몰", "라이브쇼핑", "라이브 스트리밍 중", "【LIVE】", "라이브에서",
    "초특가", "정사이즈", "착샷", "1+1", "무료배송", "입고", "재입고",
    "쿠폰", "행사", "할인 프로모션", "구매링크", "스마트스토어", "official store",
    # 12-17 实测漏网的直播/带货话术（不用裸"라이브"：会命中 라이브러리 这类频道名）
    "특가", "세일", "할인", "라이브방송", "라이브 예", "고퀄", "브랜드상품", "무배",
    "창고", "도매", "수입 대행", "give away",
]
# 达人特征：命中说明更像创作者内容（用于打分，不用于淘汰）
CREATOR_WORDS = [
    "코디", "추천", "리뷰", "후기", "언박싱", "하울", "루틴", "꿀템", "셀프",
    "스타일링", "브이로그", "일상", "ASMR", "시술", "강의", "팁",
]
# 通用变体后缀（同义词矩阵）：母词 × 这些后缀 = 一批互不重叠的频道页
DEFAULT_VARIANTS = ["추천", "후기", "셀프", "루틴", "언박싱", "코디"]

# 垂类词根的同族说法：判“这条内容跟关键词有关系吗”用（0 配额）
SYNONYMS = {
    "네일": ["nail", "네일아트", "젤", "속눈썹"],
    "운동화": ["sneaker", "스니커즈", "신발", "슈즈", "러닝화", "조깅화"],
    "남성": ["men", "mens", "남친룩", "데일리룩", "패션", "옷", "코디", "스타일"],
    "패딩": ["점퍼", "아우터", "패딩조끼"],
}


def roots_for(words_seen):
    """把候选命中的搜索词拆成词根（含同族说法），用于垂类相关性判定。"""
    roots = set()
    for w in words_seen:
        for tok in re.split(r"[\s\-/]+", (w or "").strip()):
            tok = tok.strip()
            if len(tok) >= 2:
                roots.add(tok.lower())
                for s in SYNONYMS.get(tok, []):
                    roots.add(s.lower())
    return roots


def fill_subs_api(ids, api_key, batch=50):
    """只在 --api-key 时调用：channels.list 批量补订阅数，1 unit / 50 个频道。"""
    got, units = {}, 0
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        try:
            r = requests.get("https://www.googleapis.com/youtube/v3/channels",
                             params={"part": "snippet,statistics", "id": ",".join(chunk),
                                     "key": api_key}, timeout=45)
        except requests.RequestException:
            break
        if r.status_code != 200:
            print(f"    channels.list HTTP {r.status_code}：停止补订阅数", file=sys.stderr)
            break
        units += 1
        for it in r.json().get("items", []):
            st_ = it.get("statistics", {})
            got[it["id"]] = {
                "subs": int(st_.get("subscriberCount", 0) or 0),
                "name": (it.get("snippet", {}) or {}).get("title", ""),
                "country": (it.get("snippet", {}) or {}).get("country", ""),
            }
    return got, units


def unesc(s):
    if not s:
        return ""
    try:
        return json.loads('"' + s + '"')
    except Exception:
        return s


def hangul_ratio(text):
    """谚文占“有意义字母”的比例；纯数字/符号返回 None。"""
    text = text or ""
    h, o = len(HAN.findall(text)), len(LAT.findall(text))
    return h / (h + o) if h + o else None


def parse_subs(raw):
    if not raw:
        return None
    m = re.search(r"([\d.]+)\s*([천만억])", raw)
    if m:
        return int(float(m.group(1)) * KO_UNITS[m.group(2)])
    m = re.search(r"([\d.]+)\s*([KMB])(?![\w])", raw)
    if m:
        return int(float(m.group(1)) * {"K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)])
    return None


# ------------------------------------------------- 反封号三件套（进程内共享）
# 1) 缓存：同一个搜索页/RSS 在 TTL 内只抓一次（多人复用同一份，不重复打 YouTube）
# 2) 限速：两次请求之间强制最小间隔 + 随机抖动，避免固定节奏被识别成机器人
# 3) 熔断：连续失败或收到 403/429 就停手若干小时，不再重试（重试风暴才是封号主因）
FETCH_CACHE = {}
STATE = {"last": 0.0, "fails": 0, "cooldown_until": 0.0, "blocked": "", "hits": 0, "reqs": 0}
LOCK = threading.Lock()
CACHE_TTL = float(os.environ.get("KF_CACHE_TTL", 3600))
MIN_INTERVAL = float(os.environ.get("KF_MIN_INTERVAL", 1.2))
COOLDOWN_HOURS = float(os.environ.get("KF_COOLDOWN_HOURS", 6))
HTTP_TIMEOUT = float(os.environ.get("KF_HTTP_TIMEOUT", 20))


def _ckey(url, params):
    return url + "?" + urllib.parse.urlencode(sorted((params or {}).items()))


def breaker_status():
    """(是否熔断中, 剩余秒, 触发原因)"""
    left = STATE["cooldown_until"] - time.time()
    return left > 0, max(0, int(left)), STATE["blocked"]


def reset_breaker():
    STATE.update(cooldown_until=0.0, fails=0, blocked="")


def fetch_stats():
    return dict(STATE)


def _trip(reason):
    STATE["fails"] += 1
    hard = any(k in reason for k in ("403", "429"))
    if hard or STATE["fails"] >= 3:
        STATE["cooldown_until"] = time.time() + COOLDOWN_HOURS * 3600
        STATE["blocked"] = reason
        print(f"    ⛔ 熔断 {COOLDOWN_HOURS:g} 小时（{reason}）：停止一切抓取，避免被 YouTube 封 IP",
              file=sys.stderr)
    else:
        print(f"    ⚠ 抓取失败 {STATE['fails']}/3（{reason}）", file=sys.stderr)


def get(url, params=None, tries=2):
    """所有出网都走这里：带缓存、限速、熔断。返回 None 表示这条路走不通。"""
    if time.time() < STATE["cooldown_until"]:
        return None                                  # 熔断中：一个请求都不发
    key = _ckey(url, params)
    hit = FETCH_CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        STATE["hits"] += 1
        return hit[1]
    with LOCK:
        wait = MIN_INTERVAL - (time.time() - STATE["last"])
        if wait > 0:
            time.sleep(wait + random.uniform(0, 0.5))
        STATE["last"] = time.time()
    STATE["reqs"] += 1
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=HTTP_TIMEOUT)
        except requests.RequestException as e:
            _trip(f"网络失败 {e.__class__.__name__}")
            return None
        if r.status_code == 200:
            STATE["fails"] = 0
            FETCH_CACHE[key] = (time.time(), r.text)
            return r.text
        if r.status_code in (403, 429):
            _trip(f"HTTP {r.status_code}")
            return None
        if i == tries - 1:
            _trip(f"HTTP {r.status_code}")
            return None
        time.sleep(1.5 * (i + 1))
    return None


# ---------------------------------------------------------------- L1 召回
def fetch_channel_page(word):
    """频道搜索页：白送频道名 + 订阅数（新版 UI 把订阅数放在 videoCountText 里）"""
    html = get(PAGE_URL, {"search_query": word, "hl": "ko", "gl": "KR", "sp": SP_CHANNEL})
    if html is None:
        return {}
    out = {}
    for m in re.finditer(r'"channelRenderer":\{', html):
        b = html[m.start(): m.start() + 5000]
        c = CID_RE.search(b)
        if not c:
            continue
        raw = None
        for f in ("videoCountText", "subscriberCountText"):
            mm = re.search(r'"%s":\{.*?"simpleText":"((?:[^"\\]|\\.)*)"' % f, b, re.S)
            if mm:
                v = unesc(mm.group(1))
                if "구독자" in v or "subscribers" in v:
                    raw = v
                    break
        nm = re.search(r'"title":\{"simpleText":"((?:[^"\\]|\\.)*)"', b)
        out[c.group(1)] = {"name": unesc(nm.group(1) if nm else ""), "subs": parse_subs(raw)}
    return out


def fetch_video_page(word, sp):
    """视频搜索页：只取频道号（免费标题稍后由 RSS 补，这里先留一份当兜底）"""
    html = get(PAGE_URL, {"search_query": word, "hl": "ko", "gl": "KR", "sp": sp} if sp
               else {"search_query": word, "hl": "ko", "gl": "KR"})
    if html is None:
        return {}, []
    ids, titles = [], []
    for m in re.finditer(r'"videoRenderer":\{"videoId"', html):
        b = html[m.start(): m.start() + 4000]
        c = CID_RE.search(b)
        t = re.search(r'"title":\{.*?"runs":\[\{"text":"((?:[^"\\]|\\.)*)"', b, re.S)
        if c:
            ids.append(c.group(1))
            if t:
                titles.append(unesc(t.group(1)))
    return dict.fromkeys(ids), titles


def recall(words, variants_extra, per_word_variants, pause, max_pages=24):
    """母词 × 变体 × {频道页, 视频-最新, 视频-相关} 全量召回，按频道号合并去重。"""
    pool = {}
    pages = 0

    def add(cid, src, kw, name="", subs=None, title=""):
        if not cid:
            return
        p = pool.setdefault(cid, {"name": "", "subs": None, "src": set(),
                                  "kw": set(), "page_titles": []})
        if name and not p["name"]:
            p["name"] = name
        if subs is not None and p["subs"] is None:
            p["subs"] = subs
        p["src"].add(src)
        p["kw"].add(kw)
        if title and len(p["page_titles"]) < 6 and title not in p["page_titles"]:
            p["page_titles"].append(title)

    for base in words:
        vs = list(dict.fromkeys(
            (variants_extra.get(base) or []) + [f"{base} {s}" for s in DEFAULT_VARIANTS[:per_word_variants]]))
        print(f"\n[L1] 母词 {base}  变体 {len(vs)} 个：{', '.join(vs)}")
        for q in [base] + vs:
            if pages >= max_pages:
                print(f"[L1] 已达页数上限 {max_pages}，停止召回（防封号）")
                return pool
            if breaker_status()[0]:
                print("[L1] 熔断中，停止召回")
                return pool
            ch = fetch_channel_page(q)
            for cid, info in ch.items():
                add(cid, "频道页", q, info["name"], info["subs"])
            d, dt = fetch_video_page(q, SP_DATE)
            for cid in d:
                add(cid, "视频-最新", q, title=dt[0] if dt else "")
            r, rt = fetch_video_page(q, "")
            for cid in r:
                add(cid, "视频-相关", q, title=rt[0] if rt else "")
            pages += 3
            print(f"     {q:18s} 频道页{len(ch):3d}  最新{len(d):3d}  相关{len(r):3d}  "
                  f"累计池 {len(pool)}｜已用 {pages}/{max_pages} 页")
            time.sleep(pause)
    return pool


# ---------------------------------------------------------------- L2 RSS 体检
def rss(cid):
    xml = get(RSS_URL, {"channel_id": cid})
    if not xml:
        return None
    entries = re.findall(r"<entry>.*?</entry>", xml, re.S)
    if not entries:
        return None
    dates, titles, views = [], [], []
    for e in entries:
        d = re.search(r"<published>(.*?)</published>", e)
        t = re.search(r"<media:title>(.*?)</media:title>", e)
        v = re.search(r'media:statistics views="(\d+)"', e)
        if d:
            dates.append(d.group(1))
        if t:
            titles.append(unesc(t.group(1)))
        if v:
            views.append(int(v.group(1)))
    if not dates:
        return None
    # feed 级 <title> 就是频道名（视频页召回的频道没名字时靠它补上）
    nm = re.search(r"<feed[^>]*>.*?<title>(.*?)</title>", xml, re.S)
    try:
        newest = max(dates)
        age = (datetime.now(timezone.utc)
               - datetime.fromisoformat(newest.replace("Z", "+00:00"))).days
    except ValueError:
        age = None
    return {"age": age, "titles": titles[:15], "views": views,
            "name": unesc(nm.group(1).strip()) if nm else ""}


# ---------------------------------------------------------------- L3 闸门
def subs_from_page(cid):
    """0 配额补订阅数：视频页召回的频道没有订阅数，靠频道主页 HTML 里的「구독자 N명」."""
    html = get(f"https://www.youtube.com/channel/{cid}")
    if not html:
        return None
    m = re.search(r"구독자\s*([\d.,]+)\s*([천만억]?)\s*명", html)
    if m:
        return int(float(m.group(1).replace(",", "")) * (KO_UNITS.get(m.group(2), 1) if m.group(2) else 1))
    m = re.search(r"([\d.,]+)\s*([KMB])\s*subscribers", html)
    if m:
        return int(float(m.group(1).replace(",", "")) * {"K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)])
    return None


def gate(cid, info, feed, cfg):
    """返回 (通过?, 淘汰原因, 标记列表)"""
    flags = []
    titles = (feed or {}).get("titles") or info.get("page_titles") or []
    name = info.get("name") or (feed or {}).get("name") or ""
    if not titles:
        return False, "无内容样本（RSS 与页面都没标题）", flags

    ratios = [hangul_ratio(t) for t in titles[:8]]
    ratios = [r for r in ratios if r is not None]
    if not ratios:
        return False, "标题无可判字母", flags
    if not any(r >= 0.30 for r in ratios):
        return False, "标题一条韩文都没有（外语频道）", flags
    if all(r < 0.55 for r in ratios):
        flags.append("标题多为外文（韩国号可能性大，需人看）")

    roots = info.get("roots") or set()
    if roots:
        # 只看"有几条标题命中垂类词"，命中 1 条不算数（偶发蹭词）
        hits = sum(1 for t in titles[:10] if any(r in t.lower() for r in roots))
        if any(r in name.lower() for r in roots):
            hits += 1
        need = 2 if len(titles) >= 5 else 1
        if hits < need:
            if cfg["strict_root"]:
                return False, f"标题与垂类词无关（跑题号，命中 {hits}/{len(titles[:10])}）", flags
            flags.append(f"垂类词命中仅 {hits} 条（需人看）")

    subs = info.get("subs")
    if subs is None:
        if cfg.get("defer_subs"):
            pass
        elif cfg["drop_nosubs"]:
            return False, "订阅数未知（视频页召回，未补全）", flags
        else:
            flags.append("订阅数未知")
    elif subs < cfg["subs_min"]:
        return False, f"订阅 {subs} < {cfg['subs_min']}", flags
    elif subs > cfg["subs_max"]:
        return False, f"订阅 {subs} > {cfg['subs_max']}", flags

    age = (feed or {}).get("age")
    if age is None:
        flags.append("更新时间未知")
    elif age > cfg["active_days"]:
        return False, f"末更 {age} 天前（超 {cfg['active_days']} 天）", flags

    blob = " ".join(titles[:10] + [name]).lower()
    hit_shop = [w for w in SHOP_WORDS if w.lower() in blob]
    hit_cre = [w for w in CREATOR_WORDS if w.lower() in blob]
    info["cre_hits"] = len(hit_cre)
    info["shop_hits"] = len(hit_shop)
    if len(hit_shop) >= 2 and len(hit_cre) <= 1:
        return False, f"店铺/直播货号（命中 {'+'.join(hit_shop[:3])}）", flags
    if hit_shop:
        flags.append("店铺嫌疑:" + "+".join(hit_shop[:3]))
    return True, "", flags


# ---------------------------------------------------------------- L4 可选 AI 身份判定
def ai_identity(items, limit=60):
    """只问「达人 or 店铺」，一次 30 个频道、只送标题。返回 {channel_id: 判定}"""
    key = os.environ.get("DASHSCOPE_API_KEY", "")
    if not key:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import ai_config_local as _c  # 本地 gitignored 文件
            key = getattr(_c, "DASHSCOPE_API_KEY", "")
        except Exception:
            key = ""
    if not key:
        print("[L4] 没有 DASHSCOPE_API_KEY，跳过 AI 身份判定（不影响 L1–L3 产出）")
        return {}
    base = os.environ.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    model = os.environ.get("DASHSCOPE_MODEL_LIGHT", "qwen-flash")
    todo = items[:limit]
    out = {}
    tin = tout = 0
    for i in range(0, len(todo), 30):
        batch = todo[i:i + 30]
        lines = "\n".join(f"{n}. {b['name'][:22]} | " + " / ".join(b["sample_titles"])[:110]
                          for n, b in enumerate(batch))
        prompt = (
            "这些是韩国 YouTube 频道。判断每个是「达人/创作者」还是「店铺/直播卖货号」。\n"
            "店铺特征：整屏叫卖、尺码/上架/特价话术、无个人日常。达人特征：个人风格内容、评测/穿搭/教程/日常。\n"
            "只输出 JSON 数组，元素形如 {\"i\":0,\"kind\":\"达人\",\"conf\":0-100}。\n\n" + lines)
        try:
            r = requests.post(f"{base}/chat/completions",
                              headers={"Authorization": f"Bearer {key}",
                                       "Content-Type": "application/json"},
                              json={"model": model, "messages": [{"role": "user", "content": prompt}],
                                    "temperature": 0, "max_tokens": 900}, timeout=90)
        except requests.RequestException as e:
            print(f"[L4] 调用失败 {e.__class__.__name__}，跳过 AI 判定")
            return out
        if r.status_code != 200:
            print(f"[L4] HTTP {r.status_code}，跳过 AI 判定：{r.text[:90]}")
            return out
        body = r.json()
        us = body.get("usage", {}) or {}
        tin += int(us.get("prompt_tokens", 0) or 0)
        tout += int(us.get("completion_tokens", 0) or 0)
        m = re.search(r"\[.*\]", body["choices"][0]["message"]["content"], re.S)
        if not m:
            continue
        try:
            for o in json.loads(m.group(0)):
                n = int(o.get("i", -1))
                if 0 <= n < len(batch):
                    out[batch[n]["channel_id"]] = (str(o.get("kind", "")), int(o.get("conf", 0) or 0))
        except (ValueError, KeyError, TypeError):
            continue
        print(f"[L4] 已判 {min(i + 30, len(todo))}/{len(todo)}"
              f"｜累计 token 输入 {tin} 输出 {tout}")
    if todo:
        print(f"[L4] AI 身份判定 {len(todo)} 个频道，共花输入 {tin} + 输出 {tout} tokens")
    return out


# ---------------------------------------------------------------- 主流程
def load_seen(path):
    if not path or not os.path.exists(path):
        return set()
    return set(re.findall(r"UC[\w\-]{22}", open(path, encoding="utf-8").read()))


def load_seen_supabase(url, key):
    """直接从现有网红库拉 channel_id 做排除（只读，不写库）。"""
    ids, off = set(), 0
    hdr = {"apikey": key, "Authorization": f"Bearer {key}"}
    while True:
        try:
            r = requests.get(f"{url.rstrip('/')}/rest/v1/influencers",
                             params={"select": "channel_id", "limit": 1000, "offset": off},
                             headers=hdr, timeout=90)
        except requests.RequestException as e:
            print(f"    读库失败 {e.__class__.__name__}：跳过库内排除", file=sys.stderr)
            return ids
        if r.status_code != 200:
            print(f"    读库 HTTP {r.status_code}：跳过库内排除", file=sys.stderr)
            return ids
        rows = r.json()
        ids |= {x["channel_id"] for x in rows if x.get("channel_id")}
        if len(rows) < 1000:
            return ids
        off += 1000


def save_seen(path, ids):
    if not path:
        return
    old = load_seen(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(old | set(ids))) + "\n")


def main():
    ap = argparse.ArgumentParser(description="零配额 YouTube 挖掘器（扩量+精准）")
    ap.add_argument("--words", required=True, help="母词，逗号分隔（韩语）")
    ap.add_argument("--variants", default="", help="额外变体，写成 词=变体1|变体2;词2=...")
    ap.add_argument("--variant-rounds", type=int, default=3, help="每个母词自动挂几个通用后缀（0=只用 --variants）")
    ap.add_argument("--subs-min", type=int, default=3000)
    ap.add_argument("--subs-max", type=int, default=50000)
    ap.add_argument("--active-days", type=int, default=30, help="最近N天有更新才算活")
    ap.add_argument("--exclude", default="", help="已见过的 channel_id 清单文件（每行一个或混排）")
    ap.add_argument("--supabase-url", default=os.environ.get("KF_SUPABASE_URL", ""),
                    help="给了就自动排除网红库里已有的频道（只读）")
    ap.add_argument("--supabase-key", default=os.environ.get("KF_SUPABASE_KEY", ""),
                    help="库的 anon/publishable key，配合 --supabase-url")
    ap.add_argument("--out", default="discovery_out", help="输出目录")
    ap.add_argument("--pause", type=float, default=0.8, help="每页之间的间隔秒")
    ap.add_argument("--no-rss", action="store_true", help="只召回不体检（最快）")
    ap.add_argument("--ai", action="store_true", help="额外调百炼判「达人/店铺」（花少量 token）")
    ap.add_argument("--drop-nosubs", action="store_true", help="没订阅数的候选直接淘汰（默认只标记）")
    ap.add_argument("--loose-root", action="store_true", help="垂类词没命中时只标记，不淘汰")
    ap.add_argument("--api-key", default=os.environ.get("YOUTUBE_API_KEY", ""),
                    help="给了就用 channels.list 补订阅数（每 50 个 1 unit）")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--max-pages", type=int, default=24, help="单次最多抓几个搜索页（3 页/词，防封号）")
    ap.add_argument("--ids", default="",
                    help="跳过 L1 召回，直接体检这些频道ID（文件，一行一个/URL 混排均可）")
    args = ap.parse_args()

    words = [w.strip() for w in args.words.split(",") if w.strip()]
    vmap = {}
    for chunk in args.variants.split(";"):
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            vmap[k.strip()] = [x.strip() for x in v.split("|") if x.strip()]
    cfg = {"subs_min": args.subs_min, "subs_max": args.subs_max, "active_days": args.active_days,
           "strict_root": not args.loose_root, "drop_nosubs": args.drop_nosubs}
    os.makedirs(args.out, exist_ok=True)
    seen_file = os.path.join(args.out, "seen.txt")
    seen = load_seen(args.exclude) | load_seen(seen_file)
    note = []
    if args.supabase_url and args.supabase_key:
        db = load_seen_supabase(args.supabase_url, args.supabase_key)
        if db:
            seen |= db
            note.append(f"库内 {len(db)}")
    print(f"母词 {words}｜区间 {cfg['subs_min']}-{cfg['subs_max']}｜活跃 ≤{cfg['active_days']} 天｜"
          f"排除清单 {len(seen)} 个{'（' + '，'.join(note) + '）' if note else ''}｜"
          f"上次跑过 {len(load_seen(seen_file))} 个")

    roots_all = roots_for(words)
    if args.ids:
        ids = re.findall(r"UC[\w\-]{22}", open(args.ids, encoding="utf-8").read())
        pool = {c: {"name": "", "subs": None, "src": {"指定ID"}, "kw": set(words),
                    "page_titles": []} for c in dict.fromkeys(ids)}
        for v in pool.values():
            v["roots"] = roots_all
        fresh = pool
        print(f"[L1] 指定 ID 模式：跳过召回，直接体检 {len(fresh)} 个频道（0 API 配额）")
    else:
        pool = recall(words, vmap, args.variant_rounds, args.pause, args.max_pages)
        for v in pool.values():
            v["roots"] = roots_for(v["kw"])
        fresh = {c: v for c, v in pool.items() if c not in seen}
        print(f"\n[L1] 召回去重：{len(pool)} 个频道，其中不在排除清单 {len(fresh)}")

    cfg["units_used"] = 0
    if args.api_key:
        miss = [c for c, v in fresh.items() if v.get("subs") is None]
        if miss:
            print(f"[L1b] 用 channels.list 补 {len(miss)} 个频道的订阅数（{(len(miss)+49)//50} units）…")
            got, units = fill_subs_api(miss, args.api_key)
            cfg["units_used"] += units
            for c, g in got.items():
                fresh[c]["subs"] = g["subs"] or None
                fresh[c]["country"] = g["country"]
                if not fresh[c]["name"]:
                    fresh[c]["name"] = g["name"]

    feeds = {}
    if not args.no_rss:
        ids = list(fresh)
        print(f"[L2] RSS 体检 {len(ids)} 个频道（0 API 配额）…")
        with cf.ThreadPoolExecutor(args.workers) as ex:
            feeds = dict(zip(ids, ex.map(rss, ids)))
        print(f"[L2] 拿到 feed：{sum(1 for v in feeds.values() if v)}/{len(ids)}")

    kept, dropped = [], []
    cfg["defer_subs"] = True          # 先跑不含订阅区间的闸门
    first = {cid: gate(cid, info, feeds.get(cid), cfg) for cid, info in fresh.items()}
    need = [cid for cid, (ok, _, _) in first.items()
            if ok and fresh[cid].get("subs") is None]
    if need and not args.no_rss:
        print(f"[L3b] 频道主页补订阅数 {len(need)} 个（0 API 配额）…")
        with cf.ThreadPoolExecutor(args.workers) as ex:
            filled = dict(zip(need, ex.map(subs_from_page, need)))
        print(f"[L3b] 补到：{sum(1 for v in filled.values() if v)}/{len(need)}")
        for cid, s in filled.items():
            if s is not None:
                fresh[cid]["subs"] = s
    for cid, info in fresh.items():
        f = feeds.get(cid) or {}
        ok, why, flags = gate(cid, info, feeds.get(cid), cfg)
        if info.get("country") and info["country"] != "KR":
            flags.append("频道国家=" + info["country"])
        row = {"channel_id": cid, "name": info["name"] or f.get("name") or "",
               "subs": info["subs"], "age": f.get("age"),
               "kw": "|".join(sorted(info["kw"])), "src": "+".join(sorted(info["src"])),
               "sample_titles": (f.get("titles") or info["page_titles"])[:3],
               "flags": ",".join(flags), "why": why}
        (kept if ok else dropped).append(row)

    ai = ai_identity(kept) if args.ai else {}
    if ai:
        hard, shop_rows = [], []
        for r in kept:
            kind, conf = ai.get(r["channel_id"], ("", 0))
            r["ai_kind"], r["ai_conf"] = kind, conf
            info = fresh.get(r["channel_id"], {})
            shop_hits = info.get("shop_hits", 0)
            if "店" in kind and conf >= 70:
                # AI 单独说店铺不判死；店铺话术≥1 且 AI 高置信，或话术≥2，才淘汰
                if shop_hits >= 2 or (conf >= 90 and shop_hits >= 1):
                    r["why"] = f"AI 判店铺（{conf}）+ 关键词命中 {shop_hits} 个"
                    shop_rows.append(r)
                else:
                    r["flags"] = (r["flags"] + "," if r["flags"] else "") + f"AI判店铺{conf}（需人看）"
                    hard.append(r)
            else:
                hard.append(r)
        dropped += shop_rows
        kept = hard

    cols = ["channel_id", "name", "subs", "age", "kw", "src", "ai_kind", "ai_conf", "flags", "why"]
    stamp = datetime.now().strftime("%m%d-%H%M")
    csv_path = os.path.join(args.out, f"discovery_{stamp}.csv")
    paste_path = os.path.join(args.out, f"paste_{stamp}.txt")
    kept.sort(key=lambda r: (r["age"] if r["age"] is not None else 999, -(r["subs"] or 0)))
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["频道ID", "频道名", "订阅数", "末更天数", "命中词", "来源",
                    "AI判定", "AI置信", "备注", "淘汰原因", "频道链接", "标题样本"])
        for r in kept + dropped:
            w.writerow([r[c] if c in r else "" for c in cols]
                       + [f"https://www.youtube.com/channel/{r['channel_id']}",
                          " / ".join(r["sample_titles"])])
    with open(paste_path, "w", encoding="utf-8") as f:
        for r in kept:
            f.write(f"https://www.youtube.com/channel/{r['channel_id']}\n")
    save_seen(seen_file, [r["channel_id"] for r in kept + dropped])

    print(f"\n=== 结果：通过 {len(kept)} ／ 淘汰 {len(dropped)}（召回 {len(fresh)}）"
          f"｜YouTube API 消耗 {cfg['units_used']} units ===")
    for r in kept[:15]:
        fl = ("｜" + r["flags"]) if r["flags"] else ""
        print(f"  ✓ {r['name'][:20]:22s} 订阅~{str(r['subs'] or '?'):>8} 末更{str(r['age'])+'天':>6} "
              f"{r['kw'][:16]:18s} {(' / '.join(r['sample_titles']))[:38]}{fl}")
    print("\n淘汰原因分布：")
    tally = {}
    for r in dropped:
        key = re.sub(r"\d+", "N", r["why"])[:26] or "未记录"
        tally[key] = tally.get(key, 0) + 1
    for k, v in sorted(tally.items(), key=lambda t: -t[1]):
        print(f"  {v:4d}  {k}")
    fs = fetch_stats()
    trip, left, why_block = breaker_status()
    print(f"\n抓取统计：实发 {fs['reqs']} 次｜命中缓存 {fs['hits']} 次｜"
          f"熔断{'中（' + why_block + f'，剩 {left//60} 分钟）' if trip else '未触发'}")
    print(f"清单：{csv_path}\n粘贴用（{len(kept)} 行，直接进「📥 批量导入」）：{paste_path}")


if __name__ == "__main__":
    main()
