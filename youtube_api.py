"""
YouTube Data API 工具模块
功能：关键词搜索、频道验证、活跃度检测、自动评分、邮箱扫描、配额管理
"""

import requests
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, parse_qs, quote, unquote

# ============================================================
# 配额管理
# ============================================================

class QuotaTracker:
    """追踪 YouTube API 配额使用情况（每日上限 10,000 units）"""

    DAILY_LIMIT = 10000

    def __init__(self):
        self.used = 0
        self.log = []
        # 最近一次 API 失败原因（人话）。只在失败时写入，
        # 由调用方在每次搜索开始前清空，避免旧错误误导。
        self.last_error = ""

    def consume(self, units: int, action: str):
        self.used += units
        self.log.append({"time": datetime.now().strftime("%H:%M:%S"), "units": units, "action": action})

    @property
    def remaining(self):
        return max(0, self.DAILY_LIMIT - self.used)

    def can_afford(self, units: int) -> bool:
        return self.remaining >= units


# ============================================================
# 默认配置（可在网站设置中覆盖）
# ============================================================

DEFAULT_CONFIG = {
    # 订阅量范围（上限提到5万：3K-50K 是团队目标区间，中腰部也要覆盖）
    "min_subs": 3000,
    "max_subs": 50000,
    # 活跃天数
    "days_active": 30,
    # 评分阈值（小博主商业化普遍为0，线太高会漏掉好人，45更合理）
    "score_threshold": 45,
    # 第二期评分权重（四维加权）：
    # 垂类相关度由 AI 判定（占大头，内容对口最重要）；种草关键词维度退役
    "weights": {
        "relevance": 50,         # 垂类相关度（AI判定）
        "data_health": 20,       # 数据健康度
        "frequency": 15,         # 活跃度（更新频率）
        "commercial": 15,        # 商业化历史
    },
    # AI 相关度低于这个分 → 不进主列表，收进待定区人工翻（小保险，防跑偏）
    "ai_min_relevance": 40,
    # 去重时间窗口（天）
    "dedup_rules": {
        "onboarded_days": -1,    # 已引入：永久屏蔽（-1表示永久）
        "rejected_days": 30,     # 已拒绝：30天后重新出现
        "emailed_days": 7,       # 已发邮件：7天后重新出现
        "discovered_days": 7,    # 新发现：7天后重新出现
        "eliminated_days": 90,   # 已淘汰：90天后重新出现（换季/回归的博主给二次机会）
    },
    # ---------- 挖掘强度（第二期新增） ----------
    # 每个关键词抓多少候选视频（YouTube 每页固定50条，100=翻2页，配额×2）
    "results_per_keyword": 100,
    # 搜索时间窗（近N天发布的视频）。窗口越大挖得越多，不额外花配额
    "window_days": 90,
    # Shorts 专项：额外搜一遍短视频，专捞只做 Shorts 的小博主（每词+100配额）
    "shorts_mode": True,
    # 双排序：同词按"时间+相关性"各搜一遍，挖到更多不同类型的频道（每词+100配额）
    "dual_order": True,
    # ---------- 召回方式 ----------
    # 这个开关只管「母词」怎么搜。同族变体一律只走频道搜索（每个 100 units），
    # 因为频道搜索既最省又最对口，变体本来就是为了扩量，不值得再花视频搜索的钱。
    # "channel" 只搜频道 —— 默认。100 units 直接换 50 个「本身就是干这个的」频道，
    #           跑题号进不来。代价：频道名是人名、简介里没写垂类的博主（이슬 这类）会漏
    # "both"    频道搜索(1页 100u) + 视频搜索 —— 想把上面那类博主也捞回来时用，
    #           建议同时把 shorts_mode 和 dual_order 关掉：400 → 200 units，反而更省
    # "video"   只搜视频 —— 改动前的老口径，纯靠两道闸门提准
    "recall_mode": "channel",
    # 频道搜索抓几个（一页最多 50 个 = 100 units；设 100 就是两页 200 units）
    "channel_results": 50,
    # ---------- 搜索词扩展（扩量主力） ----------
    # 每个母词自动挂几个同族说法当搜索词。0 = 只用你输入的那个词（＝改动前的行为）。
    # 为什么要它：真做球鞋的博主标题写的是 스니커즈/러닝화/나이키，不一定写「운동화」，
    # 只搜一个词就只捞到恰好用这个词的那一小撮人。同族词捞回来的人几乎不重叠，
    # 所以候选池能翻好几倍。默认 5 个变体 + 只搜频道 = 6×100 = 600 units/母词。
    "variant_count": 5,
    # 手填的额外变体（词表里没有的词用它补），格式：词=变体1|变体2;词2=变体3
    "extra_variants": "",
    # ---------- 精度闸门（0 配额） ----------
    # 店铺/直播带货号闸门：打在「已经付费拿回来的免费文本」上（频道名 + 搜索结果视频标题），
    # 命中即硬淘汰，不再花 2 units 去 verify。关掉后行为与改动前完全一致。
    "shop_gate": True,
    # 垂类相关性闸门：淘汰「只因为一条视频顺带提了关键词就进来」的跑题号。
    # 判据是频道名 + 频道简介里有没有垂类词（含同族说法），同样 0 配额。
    "vertical_gate": True,
}

# ============================================================
# 垂类关键词映射
# ============================================================

CATEGORY_KEYWORDS = {
    "家居收纳": ["자취방", "원룸", "수납", "정리", "인테리어", "집꾸미기", "다이소", "방꾸미기", "혼자 사는", "작은 방", "살림", "정리정돈"],
    "平价美妆": ["가성비 화장품", "학생 메이크업", "올리브영", "데일리 메이크업", "로드샵", "맑은 메이크업", "출근 메이크업", "화장품 추천", "선크림", "립", "파운데이션"],
    "宿舍好物": ["대학생 필수템", "기숙사", "개강 준비물", "대학생 브이로그", "기숙사 꾸미기", "자취생"],
    "通勤配件": ["직장인 가방", "출근 가방", "미니백", "통근룩", "왓츠인마이백", "가벼운 가방", "데일리백", "출근룩"],
    "宠物用品": ["고양이", "강아지", "반려동물", "펫용품", "펫테리어", "집사", "냥이", "멍이"],
    "学生用品": ["문구", "공부 브이로그", "필통", "아이패드 공부", "다이소 문구", "스터디", "공부템"],
}

# 种草/性价比关键词
VALUE_KEYWORDS = [
    "가성비", "학생", "자취", "다이소", "로드샵", "저렴", "꿀템", "인생템",
    "필수템", "추천", "리뷰", "후기", "언박싱", "haul", "만원", "직장인",
    "데일리", "실용", "템", "쇼핑", "구매",
]

# 商业化标记关键词
COMMERCIAL_KEYWORDS = [
    "협찬", "광고", "sponsored", "#ad", "제공", "체험단", "이벤트",
    "구매링크", "할인코드", "프로모션", "제휴",
]

# 商品链接域名（出现在描述中说明有商业化）
PRODUCT_LINK_DOMAINS = [
    "coupang.com", "naver.com/shop", "smartstore.naver.com",
    "musinsa.com", "oliveyoung.co.kr", "yes24.com",
    "11st.co.kr", "gmarket.co.kr", "sivillage.com",
]

# 邮箱正则
EMAIL_REGEX = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')


# ============================================================
# API 基础调用
# ============================================================

BASE_URL = "https://www.googleapis.com/youtube/v3"


def _classify_error(resp) -> str:
    """把 YouTube API 的错误响应翻译成人话或内部标记。
    返回特殊标记："quota"=配额真耗尽，"rate_limited"=限流可重试，"server"=服务端故障可重试；
    其余直接返回可展示给用户的中文原因。
    """
    try:
        info = resp.json()
        err = info.get("error", {})
        errors = err.get("errors") or [{}]
        reason = errors[0].get("reason", "")
        message = err.get("message", "")
    except Exception:
        reason, message = "", ""

    code = resp.status_code
    if code == 403:
        if reason in ("quotaExceeded", "dailyLimitExceeded"):
            return "quota"
        if reason in ("userRateLimitExceeded", "rateLimitExceeded"):
            return "rate_limited"  # 每秒限流，可重试
        if reason == "accessNotGranted":
            return "这个 Key 还没开通 YouTube Data API v3，去 Google Cloud Console「API 和服务→库」里点启用"
        if reason in ("ipRefererMismatch", "blocked", "forbidden"):
            return "API Key 被 IP/域名 限制了，去 Google Cloud Console「凭据」里编辑这个 Key 放开限制"
        return f"访问被拒绝（{reason or code}），检查 Key 是否有效"
    if code == 400:
        if "key" in message.lower() or "api key" in message.lower():
            return "API Key 无效，检查一下是不是复制全了、有没有多余空格"
        return f"请求有误：{message or '参数问题'}"
    if code == 429:
        return "rate_limited"
    if code >= 500:
        return "server"  # YouTube 服务端临时故障，可重试
    return f"YouTube 接口异常（HTTP {code}），稍后再试"


def _get(url: str, params: dict, api_key: str, quota: QuotaTracker, cost: int, action: str,
         max_retries: int = 2) -> dict | None:
    """通用 GET 请求：配额检查 + 自动重试 + 错误翻译成人话。
    成功返回数据 dict；失败返回 None，并把原因写入 quota.last_error。
    重试策略：网络超时/限流/5xx 最多重试 max_retries 次（递增等待）；
    Key 无效、API 未启用这类错误重试也没用，直接返回。
    """
    if not quota.can_afford(cost):
        quota.last_error = "今日配额不足，换个 Key 或明天再试"
        return None
    params["key"] = api_key
    for attempt in range(max_retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=15)
        except requests.exceptions.RequestException:
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            quota.last_error = "网络不通（连不上 YouTube 接口），检查网络/代理后重试"
            return None

        if resp.status_code == 200:
            quota.consume(cost, action)
            return resp.json()

        kind = _classify_error(resp)
        if kind == "quota":
            quota.used = QuotaTracker.DAILY_LIMIT
            quota.last_error = "今日 YouTube 配额已用完（10,000 units），明天自动恢复，或换一个 API Key"
            return None
        if kind in ("rate_limited", "server"):
            if attempt < max_retries:
                time.sleep(2.0 * (attempt + 1))
                continue
            quota.last_error = "YouTube 接口限流或临时故障，稍等一两分钟再试"
            return None
        # Key 无效 / API 未启用 / IP 限制等：重试无意义
        quota.last_error = kind
        return None
    return None


# ============================================================
# 搜索模块
# ============================================================

def search_videos(keyword: str, api_key: str, quota: QuotaTracker,
                  max_results: int = 50, order: str = "date",
                  window_days: int = 60, shorts_only: bool = False) -> list[dict]:
    """
    按关键词搜索视频，支持翻页：YouTube 每页固定最多 50 条、100 units，
    想抓 100/150 条就翻页 2/3 次，抓满 max_results 或没有下一页为止。
    shorts_only=True 时只搜 Shorts 短视频（videoDuration=short）。
    消耗：100 units/页
    默认按上传时间排序 + 限近N天：小博主活跃更新更容易被搜到，
    大频道的老热门视频不再霸占前排，候选池里小频道比例显著提高。
    """
    published_after = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    results = []
    seen_video_ids = set()
    page_token = None

    while len(results) < max_results:
        page_size = min(50, max_results - len(results))
        params = {
            "part": "snippet",
            "q": keyword,
            "type": "video",
            "maxResults": page_size,
            "order": order,
            "publishedAfter": published_after,
            "regionCode": "KR",
            "relevanceLanguage": "ko",
        }
        if shorts_only:
            params["videoDuration"] = "short"
        if page_token:
            params["pageToken"] = page_token

        data = _get(f"{BASE_URL}/search", params, api_key, quota, 100, f"搜索: {keyword}")
        if not data:
            break  # 失败原因已记录在 quota.last_error

        for item in data.get("items", []):
            snippet = item["snippet"]
            thumbs = snippet.get("thumbnails", {})
            vid = item["id"]["videoId"]
            if vid in seen_video_ids:
                continue
            seen_video_ids.add(vid)
            results.append({
                "video_id": vid,
                "title": snippet["title"],
                "channel_id": snippet["channelId"],
                "channel_name": snippet["channelTitle"],
                "published_at": snippet["publishedAt"],
                "description": snippet.get("description", ""),
                "thumbnail_url": thumbs.get("medium", thumbs.get("default", {})).get("url", ""),
            })

        page_token = data.get("nextPageToken")
        if not page_token:
            break  # 没有下一页了

    return results


# ============================================================
# 频道信息模块
# ============================================================

def get_channels(channel_ids: list[str], api_key: str, quota: QuotaTracker) -> dict:
    """
    批量获取频道详情（最多50个/次）
    消耗：1 unit/次
    """
    if not channel_ids:
        return {}

    results = {}
    for i in range(0, len(channel_ids), 50):
        batch = channel_ids[i:i+50]
        params = {
            "part": "snippet,statistics,contentDetails",
            "id": ",".join(batch),
        }
        data = _get(f"{BASE_URL}/channels", params, api_key, quota, 1, f"频道详情x{len(batch)}")
        if not data:
            continue

        for item in data.get("items", []):
            cid = item["id"]
            stats = item.get("statistics", {})
            snippet = item.get("snippet", {})
            uploads_playlist = item.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
            results[cid] = {
                "channel_id": cid,
                "channel_name": snippet.get("title", ""),
                "channel_url": f"https://www.youtube.com/channel/{cid}",
                "about_url": f"https://www.youtube.com/channel/{cid}/about",
                "description": snippet.get("description", ""),
                "country": snippet.get("country", ""),
                "created_at": snippet.get("publishedAt", ""),
                # 频道级官方分类（创作者建号时自选；新版API可能不返回，拿不到就空）
                "yt_category": snippet.get("category", ""),
                "subscribers": int(stats.get("subscriberCount", 0)),
                "total_videos": int(stats.get("videoCount", 0)),
                "total_views": int(stats.get("viewCount", 0)),
                "uploads_playlist_id": uploads_playlist,
                "avatar_url": snippet.get("thumbnails", {}).get("default", {}).get("url", ""),
            }
    return results


_UC_ID_RE = re.compile(r'^UC[A-Za-z0-9_-]{22}$')
_VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
_HANDLE_CHARS_RE = re.compile(r'^[\w.-]{3,30}$')


def _parse_date_token(tok: str):
    """一个词如果是日期就返回 YYYY-MM-DD，否则返回 None。
    支持：2026-08-01 / 2026/8/1 / 2026.8.1 / 20260801 / 2026년 8월 1일"""
    t = str(tok).strip().strip(',，;；').strip()
    if not t:
        return None
    m = re.match(r'^(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일?$', t)
    if not m:
        m = re.match(r'^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$', t)
    if not m:
        m = re.match(r'^(\d{4})(\d{2})(\d{2})$', t)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1990 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def split_line_date(line: str) -> tuple:
    """把导入的一行拆成 (链接部分, 发邮件日期或None)。
    日期写在行尾、用空格/逗号隔开都行；不写日期就是 None。
    例：'https://www.youtube.com/@abc 2026-08-01' → ('https://www.youtube.com/@abc', '2026-08-01')
    """
    s = str(line).strip()
    if not s:
        return "", None
    parts = re.split(r'[\s,，;；]+', s)
    if len(parts) >= 2:
        d = _parse_date_token(parts[-1])
        if d:
            link = s[:len(s) - len(parts[-1])].rstrip(' \t,，;；').strip()
            return link, d
    return s, None


def parse_import_excel(f) -> tuple:
    """读 Excel 导入名单，返回 (链接列表, 链接→发邮件日期, 链接→挖掘人)。
    第1列=链接；第2列=发邮件日期（可空，Excel日期格/文本日期/20260801数字都认识）；
    第3列=挖掘人（可空，空着算导入操作人）。
    也兼容「链接+日期」写在同一格；空行跳过，表头行（含 链接/link/频道/channel/url 等）自动跳过。
    """
    import pandas as pd
    df = pd.read_excel(f, header=None)
    lines, dates, bys = [], {}, {}
    for i, row in df.iterrows():
        raw = str(row.iloc[0]).strip() if len(row) > 0 else ""
        if not raw or raw.lower() in ("nan", "none"):
            continue
        if i == 0 and any(k in raw.lower() for k in ("链接", "link", "频道", "channel", "url", "유튜브")):
            continue  # 表头行
        link, d = split_line_date(raw)
        if df.shape[1] >= 2:
            cell = row.iloc[1]
            s = str(cell).strip()
            if s.lower() not in ("", "nan", "none", "nat"):
                if hasattr(cell, "strftime"):  # Excel 日期格读进来是 Timestamp
                    d = cell.strftime("%Y-%m-%d")
                elif isinstance(cell, float) and cell.is_integer():
                    d = _parse_date_token(str(int(cell))) or d
                else:
                    d = _parse_date_token(s) or d
        if link:
            lines.append(link)
            if d:
                dates[link] = d
            if df.shape[1] >= 3:
                s2 = str(row.iloc[2]).strip()
                if s2.lower() not in ("", "nan", "none"):
                    bys[link] = s2
    return lines, dates, bys


def split_line_meta(line: str) -> tuple:
    """把粘贴的一行拆成 (链接, 发邮件日期或None, 挖掘人或None)。
    链接后面的词：先是日期（能识别的话），再是挖掘人；没日期就直接写挖掘人也行。
    例：'https://… 2026-08-01 艾薇李' → ('https://…', '2026-08-01', '艾薇李')
    第一个词不像链接时（如Excel公式带逗号），按老规矩整行当链接，不拆挖掘人。
    """
    s = str(line).strip()
    if not s:
        return "", None, None
    parts = re.split(r'[\s,，;；]+', s)
    t0 = parts[0].lower()
    looks_link = t0.startswith(("http://", "https://", "www.", "youtu.be/", "youtube.com/", "@", "uc", "m.youtube.", "music.youtube."))
    if len(parts) == 1 or not looks_link:
        link, d = split_line_date(s)
        return link, d, None
    toks = parts[1:]
    d = _parse_date_token(toks[0])
    by = " ".join(toks[1:]) if d else " ".join(toks)
    by = by.strip(' \t,，;；').strip() or None
    return parts[0], d, by


def _clean_line(raw) -> str:
    """清洗一行输入：去空白/引号/尖括号，剥 Excel HYPERLINK 公式和 Markdown 链接外壳。"""
    s = str(raw).strip().strip('"\'').strip().strip('<>').strip()
    m = re.search(r'HYPERLINK\(\s*"([^"]+)"', s, re.IGNORECASE)
    if m:
        s = m.group(1).strip()
    m = re.search(r'\[[^\]]*\]\(\s*(https?://[^)\s]+)\s*\)', s)
    if m:
        s = m.group(1).strip()
    return s


def _is_youtube_host(host: str) -> bool:
    host = host.lower().split(':')[0]
    return host == 'youtu.be' or 'youtube' in host


def _classify_youtube_input(raw) -> tuple[str, str]:
    """把任意一行输入归类（纯逻辑，不联网）。
    返回 (kind, value)，kind ∈
      channel_id   → value=UC频道ID（裸ID、/channel/UC…链接，含 m./music./studio. 前缀、子页面、带参数）
      handle       → value=@xxx（裸写@handle、youtube.com/@xxx 及各子页面/参数形式）
      username     → value=用户名（老式 /user/xxx 链接）
      custom       → value=名称（老式 /c/xxx 链接，或 youtube.com/裸名字 单段路径）
      video_id     → value=11位视频ID（watch?v= / youtu.be / /shorts / /live / /embed / /v/）
      unknown_token→ value=纯文本（无域名无@，按 handle 碰运气反查）
      invalid      → 播放列表/搜索页/邮箱/空行等非频道输入
    """
    s = _clean_line(raw)
    if not s:
        return ("empty", "")

    # 纯频道ID
    if _UC_ID_RE.match(s):
        return ("channel_id", s)
    # 纯 @handle
    if s.startswith('@') and _HANDLE_CHARS_RE.match(s[1:]):
        return ("handle", s)

    # 是不是链接（可能没写 https://）
    low = s.lower()
    url = None
    if re.match(r'^https?://', low):
        url = s
    elif ('youtube' in low or 'youtu.be' in low) and '.' in low and ' ' not in s:
        url = 'https://' + s

    if url:
        try:
            parts = urlsplit(url)
        except ValueError:
            return ("invalid", s)
        host = parts.netloc.lower()
        if not _is_youtube_host(host):
            return ("invalid", s)
        path = parts.path or '/'
        query = parse_qs(parts.query)

        # /channel/UC…（可能带 /videos、/about 等子页面）
        m = re.search(r'/channel/(UC[A-Za-z0-9_-]{22})', path)
        if m:
            return ("channel_id", m.group(1))
        # /@handle（可能带子页面；韩文等 Unicode 或 %XX 编码形式都支持）
        m = re.match(r'^/@([\w.-]+)', unquote(path))
        if m:
            return ("handle", '@' + m.group(1))
        # 老式 /user/用户名
        m = re.match(r'^/user/([^/?#]+)', path)
        if m:
            return ("username", unquote(m.group(1)))
        # 老式 /c/自定义名
        m = re.match(r'^/c/([^/?#]+)', path)
        if m:
            return ("custom", unquote(m.group(1)))
        # youtu.be/视频ID
        if host.split(':')[0] == 'youtu.be':
            seg = path.lstrip('/').split('/')[0]
            if _VIDEO_ID_RE.match(seg):
                return ("video_id", seg)
        # watch?v=视频ID
        if path.rstrip('/') in ('/watch', '') and 'v' in query:
            v = query['v'][0]
            if _VIDEO_ID_RE.match(v):
                return ("video_id", v)
        # /shorts、/live、/embed、/v/ 视频ID
        m = re.match(r'^/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{11})', path)
        if m:
            return ("video_id", m.group(1))
        # 播放列表、搜索页：明确不是频道
        if path.startswith('/playlist') or path.startswith('/results'):
            return ("invalid", s)
        # 单段裸路径（youtube.com/某名字）：按自定义名处理（支持韩文等）
        segs = [x for x in path.split('/') if x]
        if len(segs) == 1 and re.match(r'^[\w.-]+$', unquote(segs[0])):
            return ("custom", unquote(segs[0]))
        return ("invalid", s)

    # 非链接的纯文本：handle 风格的词碰运气反查（含韩文等）；含@的（邮箱等）直接判非频道
    if re.match(r'^[\w.-]+$', s):
        return ("unknown_token", s)
    return ("invalid", s)


def _fetch_channel_id_from_html(url: str):
    """兜底：直接抓频道页 HTML 提取频道ID（老式 /c/ 链接 API 查不到时用）。失败返回 None。"""
    try:
        r = requests.get(url, timeout=8, allow_redirects=True, headers={
            "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
            "Accept-Language": "ko,en;q=0.8",
        })
        if r.status_code != 200:
            return None
        html = r.text
        for pat in (r'"channelId":"(UC[A-Za-z0-9_-]{22})"',
                    r'"browseId":"(UC[A-Za-z0-9_-]{22})"',
                    r'/channel/(UC[A-Za-z0-9_-]{22})'):
            m = re.search(pat, html)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _resolve_handle(handle: str, api_key: str, quota: QuotaTracker):
    """官方 forHandle 反查频道ID，1 unit/个。"""
    data = _get(f"{BASE_URL}/channels", {"part": "id", "forHandle": handle},
                api_key, quota, 1, f"解析{handle}")
    items = data.get("items", []) if data else []
    return items[0]["id"] if items else None


def _resolve_username(name: str, api_key: str, quota: QuotaTracker):
    """老式用户名 forUsername 反查，1 unit/个。"""
    data = _get(f"{BASE_URL}/channels", {"part": "id", "forUsername": name},
                api_key, quota, 1, f"解析用户名{name}")
    items = data.get("items", []) if data else []
    return items[0]["id"] if items else None


def _resolve_custom(name: str, api_key: str, quota: QuotaTracker):
    """老式 /c/ 自定义名：先按 handle 碰运气，再抓网页兜底。"""
    cid = _resolve_handle('@' + name, api_key, quota)
    if cid:
        return cid
    quoted = quote(name)
    for url in (f"https://www.youtube.com/c/{quoted}", f"https://www.youtube.com/{quoted}"):
        cid = _fetch_channel_id_from_html(url)
        if cid:
            return cid
    return None


def resolve_channel_ids(raw_ids: list[str], api_key: str, quota: QuotaTracker,
                        fail_reasons: dict = None) -> tuple[list[str], list[str], dict]:
    """
    把混合输入统一解析成有效的 UC 频道ID（全格式版）。
    支持：UC频道ID / /channel/UC… / @handle（裸写或链接）/ 老式 /user/ 与 /c/ 链接 /
    youtube.com/裸名字 / 视频链接（watch、youtu.be、Shorts、直播、embed，自动反查所属频道）/
    m.、music.、studio. 子域名 / 带任意参数与子页面 / Excel超链接公式。
    返回：(按输入顺序去重后的有效频道ID列表, 无法解析的原始行列表, 频道ID→原始行映射)
    fail_reasons（可选）：传入 dict 时，按 原始行→原因 写入，原因分
    "格式无法识别" / "频道已不存在" / "视频链接失效" 三类，供页面分组提示。
    """
    tasks = []   # (序号, kind, value, 原始行)
    failed_lines = []
    for i, raw in enumerate(raw_ids):
        kind, value = _classify_youtube_input(raw)
        if kind == "empty":
            continue
        if kind == "invalid":
            cleaned = _clean_line(raw)
            failed_lines.append(cleaned)
            if fail_reasons is not None:
                fail_reasons[cleaned] = "格式无法识别（不是频道链接/handle）"
            continue
        if kind == "unknown_token":
            kind, value = "handle", '@' + value
        tasks.append((i, kind, value, str(raw).strip()))

    results = {}   # 序号 → 频道ID

    # 频道ID：直接有效，零消耗
    for i, kind, value, _raw in tasks:
        if kind == "channel_id":
            results[i] = value

    # handle：逐个 forHandle 反查（1 unit/个）；查不到再抓网页兜底（零配额）
    for i, kind, value, _raw in tasks:
        if kind == "handle":
            cid = _resolve_handle(value, api_key, quota)
            if not cid:
                cid = _fetch_channel_id_from_html(
                    f"https://www.youtube.com/@{quote(value[1:])}")
            if cid:
                results[i] = cid

    # 老式用户名
    for i, kind, value, _raw in tasks:
        if kind == "username":
            cid = _resolve_username(value, api_key, quota)
            if cid:
                results[i] = cid

    # 老式自定义名 / 裸名字
    for i, kind, value, _raw in tasks:
        if kind == "custom":
            cid = _resolve_custom(value, api_key, quota)
            if cid:
                results[i] = cid

    # 视频链接：50个一批反查所属频道（1 unit/批）
    video_tasks = [(i, value) for i, kind, value, _raw in tasks if kind == "video_id"]
    vid2channel = {}
    for start in range(0, len(video_tasks), 50):
        chunk = video_tasks[start:start + 50]
        data = _get(f"{BASE_URL}/videos",
                    {"part": "snippet", "id": ",".join(v for _i, v in chunk)},
                    api_key, quota, 1, f"反查{len(chunk)}个视频所属频道")
        if data:
            for item in data.get("items", []):
                vid2channel[item.get("id", "")] = item.get("snippet", {}).get("channelId", "")
    for i, value in video_tasks:
        cid = vid2channel.get(value)
        if cid:
            results[i] = cid

    # 按输入顺序收集、去重
    valid = []
    seen = set()
    raw_by_id = {}   # 频道ID → 原始行（第一次出现的那行）
    for i, kind, value, raw in tasks:
        cid = results.get(i)
        if cid and cid not in seen:
            seen.add(cid)
            valid.append(cid)
            raw_by_id[cid] = raw
        elif not cid:
            failed_lines.append(raw)
            if fail_reasons is not None:
                fail_reasons[raw] = ("视频链接失效，反查不到所属频道" if kind == "video_id"
                                     else "频道已不存在（YouTube 查无此号）")

    return valid, failed_lines, raw_by_id


# ============================================================
# 活跃度检测 + 数据采集
# ============================================================

def get_recent_uploads(uploads_playlist_id: str, api_key: str, quota: QuotaTracker,
                       max_results: int = 10) -> list[dict]:
    """获取频道最近上传的视频列表，消耗：1 unit"""
    if not uploads_playlist_id:
        return []
    params = {
        "part": "snippet,contentDetails",
        "playlistId": uploads_playlist_id,
        "maxResults": max_results,
    }
    data = _get(f"{BASE_URL}/playlistItems", params, api_key, quota, 1, "最近上传")
    if not data:
        return []

    videos = []
    for item in data.get("items", []):
        snippet = item["snippet"]
        thumbs = snippet.get("thumbnails", {})
        videos.append({
            "video_id": item["contentDetails"]["videoId"],
            "title": snippet["title"],
            "published_at": snippet["publishedAt"],
            "description": snippet.get("description", ""),
            "thumbnail_url": thumbs.get("medium", thumbs.get("default", {})).get("url", ""),
        })
    return videos


def get_video_stats(video_ids: list[str], api_key: str, quota: QuotaTracker) -> dict:
    """批量获取视频播放量等数据，消耗：1 unit/次（最多50个）"""
    if not video_ids:
        return {}

    results = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i:i+50]
        params = {
            "part": "statistics,snippet",
            "id": ",".join(batch),
        }
        data = _get(f"{BASE_URL}/videos", params, api_key, quota, 1, f"视频数据x{len(batch)}")
        if not data:
            continue

        for item in data.get("items", []):
            vid = item["id"]
            stats = item.get("statistics", {})
            snippet = item.get("snippet", {})
            results[vid] = {
                "views": int(stats.get("viewCount", 0)),
                "likes": int(stats.get("likeCount", 0)),
                "comments": int(stats.get("commentCount", 0)),
                "title": snippet.get("title", ""),
                "tags": snippet.get("tags", []),
                "description": snippet.get("description", ""),
                # 视频级官方分类编号（创作者上传时自选，给 AI 判垂类当佐证）
                "category_id": str(snippet.get("categoryId", "")),
            }
    return results


# ============================================================
# 邮箱扫描
# ============================================================

def extract_emails(texts: list[str]) -> list[str]:
    """从多段文本中提取邮箱地址"""
    emails = set()
    for text in texts:
        if text:
            found = EMAIL_REGEX.findall(text)
            for email in found:
                # 过滤掉明显不是邮箱的（如 example@... 或文件名）
                if not any(skip in email.lower() for skip in ["example", "test", "image", "photo"]):
                    emails.add(email.lower())
    return list(emails)


# ============================================================
# 商业化历史检测
# ============================================================

def detect_commercial_history(descriptions: list[str], tags_list: list[list[str]]) -> dict:
    """
    检测频道是否有商业化历史
    返回：{"has_commercial": bool, "evidence": list[str], "score": int}
    """
    all_text = " ".join(descriptions).lower()
    all_tags = " ".join(" ".join(t) for t in tags_list).lower()
    combined = f"{all_text} {all_tags}"

    evidence = []

    # 检查商业化关键词
    for kw in COMMERCIAL_KEYWORDS:
        if kw.lower() in combined:
            evidence.append(kw)

    # 检查商品链接
    for domain in PRODUCT_LINK_DOMAINS:
        if domain in combined:
            evidence.append(f"商品链接({domain})")

    has_commercial = len(evidence) > 0

    # 评分：有明确广告标记=满分，有商品链接=高分，有暗示=中分
    if any(kw in evidence for kw in ["협찬", "광고", "sponsored", "#ad"]):
        score = 25
    elif any("商品链接" in e for e in evidence):
        score = 20
    elif evidence:
        score = 15
    else:
        score = 5  # 没有商业化痕迹也给基础分（新博主也可能愿意接）

    return {"has_commercial": has_commercial, "evidence": evidence[:5], "score": score}


# ============================================================
# YouTube 官方分类编号表（固定的几十个，全球统一）
# 创作者上传视频/建频道时自己选的，只能当佐证、不能当标准答案
# ============================================================

YT_CATEGORY_NAMES = {
    "1": "Film & Animation", "2": "Autos & Vehicles", "10": "Music",
    "15": "Pets & Animals", "17": "Sports", "19": "Travel & Events",
    "20": "Gaming", "22": "People & Blogs", "23": "Comedy",
    "24": "Entertainment", "25": "News & Politics", "26": "Howto & Style",
    "27": "Education", "28": "Science & Technology", "29": "Nonprofits & Activism",
}


# ============================================================
# 频道完整验证流程
# ============================================================

def _median(values: list) -> float:
    """求中位数（空列表返回0）。比平均值更抗单条爆款/冷门的干扰。"""
    if not values:
        return 0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2


def verify_channel(channel_info: dict, api_key: str, quota: QuotaTracker,
                   config: dict = None, allow_inactive: bool = False) -> dict | None:
    """
    对单个频道做完整验证和数据采集
    返回增强后的频道信息，不活跃返回 None
    allow_inactive=True 时（批量导入补全用）：没有上传/不活跃的频道也保留，照常采集能拿到的数据
    """
    if config is None:
        config = DEFAULT_CONFIG

    days_active = config.get("days_active", 30)

    # 获取最近上传
    uploads = get_recent_uploads(channel_info["uploads_playlist_id"], api_key, quota, max_results=10)
    if not uploads:
        return channel_info if allow_inactive else None

    # 检查活跃度
    latest_upload = uploads[0]["published_at"]
    latest_date = datetime.fromisoformat(latest_upload.replace("Z", "+00:00"))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_active)

    if latest_date < cutoff and not allow_inactive:
        return None  # 不活跃

    # 获取最近视频的播放数据
    video_ids = [v["video_id"] for v in uploads]
    video_stats = get_video_stats(video_ids, api_key, quota)

    # 计算近30天数据
    recent_views = []
    all_views = []          # 全部拉到的视频播放量（≤10条），用于中位数健康度
    recent_titles = []
    recent_descriptions = []
    recent_thumbnails = []
    recent_tags = []
    recent_cat_ids = []     # 近期视频的官方分类编号（佐证AI判垂类）

    for v in uploads:
        pub_date = datetime.fromisoformat(v["published_at"].replace("Z", "+00:00"))
        vid = v["video_id"]
        if vid in video_stats:
            all_views.append(video_stats[vid]["views"])
        if pub_date >= cutoff and vid in video_stats:
            recent_views.append(video_stats[vid]["views"])
            recent_titles.append(v["title"])
            recent_descriptions.append(video_stats[vid].get("description", ""))
            recent_tags.append(video_stats[vid].get("tags", []))
            cid_ = video_stats[vid].get("category_id", "")
            if cid_:
                recent_cat_ids.append(cid_)
        recent_thumbnails.append({
            "title": v["title"],
            "url": v["thumbnail_url"],
            "date": v["published_at"][:10],
        })

    avg_views = int(sum(all_views) / len(all_views)) if all_views else 0
    subscribers = channel_info["subscribers"]
    # 数据健康度用「近10条中位数」算播/订比：
    # 平均值容易被一条爆款拉飞，也被冷门视频拉垮；中位数才是这个频道的真实常态水平
    median_views = _median(all_views)
    view_sub_ratio = (median_views / subscribers * 100) if subscribers > 0 else 0

    # 邮箱扫描（从频道描述 + 视频描述中提取）
    all_texts_for_email = [channel_info.get("description", "")] + recent_descriptions
    emails = extract_emails(all_texts_for_email)

    # 商业化历史检测
    commercial = detect_commercial_history(recent_descriptions, recent_tags)

    # 近期视频官方分类汇总（如 "Howto & Style×3 · People & Blogs×2"），给 AI 当佐证
    yt_video_categories = ""
    if recent_cat_ids:
        counts: dict = {}
        for cid_ in recent_cat_ids:
            counts[cid_] = counts.get(cid_, 0) + 1
        top = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:3]
        yt_video_categories = " · ".join(
            f"{YT_CATEGORY_NAMES.get(cid_, cid_)}×{n}" for cid_, n in top
        )

    # 组装结果
    channel_info.update({
        "last_upload": latest_upload[:10],
        "last_upload_days_ago": (datetime.now(timezone.utc) - latest_date).days,
        "recent_uploads_count": len(uploads),
        "recent_video_count_30d": len(recent_views),
        "avg_views_30d": avg_views,
        "median_views": int(median_views),   # 近10条中位数（播/订比按它算）
        "view_sub_ratio": round(view_sub_ratio, 1),
        "recent_titles": recent_titles[:5],
        "recent_thumbnails": recent_thumbnails[:5],
        # 简介和标签用于垂类"三合一"判断（截断省内存，关键词一般在前300字）
        "recent_descriptions": [d[:300] for d in recent_descriptions[:5]],
        "recent_tags": recent_tags[:5],
        "yt_video_categories": yt_video_categories,
        "emails": emails,
        "commercial_history": commercial,
    })
    return channel_info


# ============================================================
# 自动评分模块（可配置权重）
# ============================================================

def score_channel(channel_info: dict, config: dict = None) -> dict:
    """
    第二期评分：四维加权（每维先算 0-100 原始分，再按权重折算）。
    默认权重：垂类相关度50 / 数据健康度20 / 活跃度15 / 商业化15（设置页可调）。

    垂类相关度来自 AI 分析（ai_relevance 字段）；AI 没跑或失败时按中性50计，
    不影响挖掘流程。种草关键词、关键词匹配垂直度两个旧维度已退役。

    返回 dict 里每个维度有两个值：
      xxx_raw  = 0-100 原始分（给人看的真实水平）
      xxx      = 按权重折算后的贡献分（四项相加=总分）
    """
    if config is None:
        config = DEFAULT_CONFIG
    weights = {**DEFAULT_CONFIG["weights"], **config.get("weights", {})}

    scores = {}

    # 1. 垂类相关度（AI判定，0-100）
    w = weights.get("relevance", 50)
    raw_rel = channel_info.get("ai_relevance", 50)
    try:
        raw_rel = max(0, min(100, int(round(float(raw_rel)))))
    except (TypeError, ValueError):
        raw_rel = 50
    scores["relevance_raw"] = raw_rel
    scores["relevance"] = round(raw_rel * w / 100)

    # 2. 数据健康度：播/订比（近10条中位数）分档
    w = weights.get("data_health", 20)
    ratio = channel_info.get("view_sub_ratio", 0)
    if ratio >= 10:
        raw_data = 100
    elif ratio >= 5:
        raw_data = 75
    elif ratio >= 2:
        raw_data = 50
    elif ratio >= 1:
        raw_data = 35
    else:
        raw_data = 20
    scores["data_health_raw"] = raw_data
    scores["data_health"] = round(raw_data * w / 100)

    # 3. 活跃度：近30天更新条数分档（满档≥4条：小博主周更就算稳定）
    w = weights.get("frequency", 15)
    recent_count = channel_info.get("recent_video_count_30d", 0)
    if recent_count >= 4:
        raw_freq = 100
    elif recent_count == 3:
        raw_freq = 80
    elif recent_count == 2:
        raw_freq = 65
    elif recent_count == 1:
        raw_freq = 40
    else:
        raw_freq = 15
    scores["frequency_raw"] = raw_freq
    scores["frequency"] = round(raw_freq * w / 100)

    # 4. 商业化历史：检测器输出 5/15/20/25 → 折算成 0-100
    w = weights.get("commercial", 15)
    raw_comm_source = channel_info.get("commercial_history", {}).get("score", 5)
    raw_comm = round(raw_comm_source / 25 * 100)
    scores["commercial_raw"] = raw_comm
    scores["commercial"] = round(raw_comm * w / 100)

    # 总分 = 四项贡献分相加（权重和正常是100；如果被调过，按比例归一）
    total = scores["relevance"] + scores["data_health"] + scores["frequency"] + scores["commercial"]
    total_w = (weights.get("relevance", 50) + weights.get("data_health", 20)
               + weights.get("frequency", 15) + weights.get("commercial", 15))
    if total_w and total_w != 100:
        total = round(total * 100 / total_w)
    scores["total"] = total

    return scores


def split_main_pending(results: list[dict], min_score: int, ai_gate: int) -> tuple[list, list]:
    """
    把挖掘结果分流成（主列表, 待定区）。任何一条没过线都进待定区（不直接丢人）：
      ① 综合评分 < min_score
      ② AI 实际分析过 且 相关度 < ai_gate（垂类明显跑偏的小保险）
    ai_gate 设为 0 表示关闭相关度红线。AI 没分析过的频道不受红线影响。
    """
    main, pending = [], []
    for r in results:
        total = r.get("scores", {}).get("total", 0)
        low_score = total < min_score
        low_rel = bool(r.get("ai_analyzed")) and r.get("ai_relevance", 100) < ai_gate
        (pending if (low_score or low_rel) else main).append(r)
    return main, pending


# ============================================================
# 去重判断
# ============================================================

def should_exclude(channel_id: str, db_records: list[dict], config: dict = None) -> bool:
    """
    判断某频道是否应被排除（已在库中且未过冷却期）
    db_records: 公共库中的所有记录
    config: 去重规则配置
    """
    if config is None:
        config = DEFAULT_CONFIG

    rules = config.get("dedup_rules", DEFAULT_CONFIG["dedup_rules"])
    today = datetime.now()

    for record in db_records:
        if record.get("channel_id") != channel_id:
            continue

        status = record.get("status", "新发现")
        # 获取状态变更日期（或添加日期）
        date_str = record.get("status_date") or record.get("added_date", "")
        if not date_str:
            return False  # 没有日期信息：放出来让人工判断，别悄悄藏掉
        try:
            status_date = datetime.strptime(date_str[:10], "%Y-%m-%d")
        except ValueError:
            return False  # 日期格式坏了：同样放出来，别误伤

        days_since = (today - status_date).days

        if status == "已引入":
            limit = rules.get("onboarded_days", -1)
            if limit == -1:
                return True  # 永久屏蔽
            return days_since < limit

        elif status == "已拒绝":
            limit = rules.get("rejected_days", 30)
            return days_since < limit

        elif status == "已发邮件":
            limit = rules.get("emailed_days", 7)
            return days_since < limit

        elif status == "新发现":
            limit = rules.get("discovered_days", 7)
            return days_since < limit

        elif status == "已淘汰":
            limit = rules.get("eliminated_days", 90)
            if limit == -1:
                return True  # 也支持配成永久
            return days_since < limit

    return False  # 不在库中，不排除


# ============================================================
# 完整搜索+验证流程
# ============================================================

def estimate_search_cost(config: dict = None, keyword: str = None) -> int:
    """预估单个母词一次搜索的配额成本（只算搜索，不含逐频道验证约2-3 units/频道）。
    视频搜索翻页每页100 units；Shorts专项+1页；双排序再+1页；频道搜索按页数另加。

    开了搜索词扩展时要按「母词 + N 个变体」一起算：
      · 母词走 recall_mode 指定的口径
      · 变体一律只走频道搜索（每个 channel_results 页 × 100 units）
    不传 keyword（设置页预估）时按满额 variant_count 算，是个上限。
    """
    if config is None:
        config = DEFAULT_CONFIG
    try:
        n_var = max(0, int(config.get("variant_count", 5)))
    except (TypeError, ValueError):
        n_var = 5
    if keyword:
        n_var = max(0, len(expand_keyword(keyword, config)) - 1)

    mode = str(config.get("recall_mode", "channel")).lower()
    chan_pages = max(1, -(-int(config.get("channel_results", 50)) // 50))  # 向上取整
    cost = 0
    if mode in ("both", "video"):
        pages = max(1, -(-int(config.get("results_per_keyword", 100)) // 50))
        cost += pages * 100
        if config.get("shorts_mode", True):
            cost += 100
        # 修正：这里的默认值以前写 False，而 search_and_verify 实际默认 True，
        # 导致配置里没有 dual_order 这个键时界面报的预估配额一直偏低 100
        if config.get("dual_order", True):
            cost += 100
    if mode in ("both", "channel"):
        cost += chan_pages * 100
    cost += n_var * chan_pages * 100
    return cost


def _merge_videos(base: list[dict], extra: list[dict]) -> list[dict]:
    """合并两次搜索的视频列表，按 video_id 去重（保持顺序）"""
    seen = {v["video_id"] for v in base}
    merged = list(base)
    for v in extra:
        if v["video_id"] not in seen:
            seen.add(v["video_id"])
            merged.append(v)
    return merged


# ============================================================
# 店铺 / 直播带货号闸门（0 配额）
#
# 为什么需要：搜索已限定 regionCode=KR + relevanceLanguage=ko，订阅区间和近30天活跃
# 也都在卡，但真正污染结果的不是外语号——是韩国本土的店铺号和直播带货号：
# 韩文标题、订阅数落在区间、天天开播，三道闸门全部放行。
# 判据打在「已经付费拿回来的免费文本」上（channels.list 的频道名/简介 + search.list
# 的视频标题），所以在花 2 units 做 verify 之前就能淘汰，既提准又省配额。
#
# 词表口径来自离线复验：对 20 个真达人零误杀。刻意不收裸「라이브」（会命中
# 마이라이브러리 这类频道名）和「정품」（会命中讲假货的达人内容）。
# ============================================================

SHOP_WORDS = [
    "쇼핑몰", "라이브쇼핑", "라이브 스트리밍 중", "【LIVE】", "라이브에서",
    "초특가", "정사이즈", "착샷", "1+1", "무료배송", "입고", "재입고",
    "쿠폰", "행사", "할인 프로모션", "구매링크", "스마트스토어", "official store",
    "특가", "세일", "할인", "라이브방송", "라이브 예", "고퀄", "브랜드상품", "무배",
    "창고", "도매", "수입 대행", "give away",
]

CREATOR_WORDS = [
    "코디", "추천", "리뷰", "후기", "언박싱", "하울", "루틴", "꿀템", "셀프",
    "스타일링", "브이로그", "일상", "ASMR", "시술", "강의", "팁",
]

# 每轮 search_and_verify 的闸门统计，界面层可选读取（不影响返回值和任何老调用）
GATE_STATS: dict = {"offtopic_dropped": [], "shop_dropped": [], "flagged": [], "non_kr": 0}


def shop_signal(name: str, titles: list[str], description: str = "") -> tuple[list, list, list]:
    """
    数一数店铺特征词和达人特征词。
    返回 (强信号店铺词, 强信号达人词, 简介里的店铺词)。

    强信号只看频道名 + 视频标题：这两处是店铺号自己写的招牌话术，最不会冤枉人。
    简介太长、真达人也会写「合作/优惠」，所以简介命中只作软标记，不参与硬淘汰。
    """
    strong = " ".join([name or ""] + [t for t in (titles or [])[:10] if t]).lower()
    hit_shop = [w for w in SHOP_WORDS if w.lower() in strong]
    hit_cre = [w for w in CREATOR_WORDS if w.lower() in strong]
    desc = (description or "").lower()
    hit_desc = [w for w in SHOP_WORDS if w.lower() in desc]
    return hit_shop, hit_cre, hit_desc


def apply_shop_gate(info: dict, titles: list[str]) -> tuple[bool, str, list[str]]:
    """
    对单个候选频道跑闸门。返回 (是否保留, 淘汰原因, 软标记列表)。
    规则（离线复验过的口径）：
      · 店铺词 ≥2 且达人词 ≤1 → 硬淘汰
      · 店铺词 ≥2 但达人词 ≥2 → 保留，打「疑似店铺，需人看」
      · 简介里店铺词 ≥3 且强信号没判死 → 保留，打软标记
      · country 非 KR → 只打标记不淘汰（韩国人海外建号很常见，硬卡会误杀）
    """
    flags: list[str] = []
    hit_shop, hit_cre, hit_desc = shop_signal(
        info.get("channel_name", ""), titles, info.get("description", ""))

    if len(hit_shop) >= 2 and len(hit_cre) <= 1:
        return False, f"店铺/直播带货号（命中 {'+'.join(hit_shop[:3])}）", flags

    if len(hit_shop) >= 2:
        flags.append(f"疑似店铺（{'+'.join(hit_shop[:3])}，但达人词 {len(hit_cre)} 个，需人看）")
    elif len(hit_desc) >= 3 and len(hit_cre) <= 1:
        flags.append(f"简介含促销话术（{'+'.join(hit_desc[:3])}，需人看）")

    country = (info.get("country") or "").upper()
    if country and country != "KR":
        flags.append(f"频道国家={country}")

    return True, "", flags


def search_channels(keyword: str, api_key: str, quota: QuotaTracker,
                    max_results: int = 50, order: str = "relevance") -> list[dict]:
    """
    按关键词搜「频道」而不是搜视频（type=channel）。消耗：100 units/页，一页最多 50 个频道。

    为什么要它：搜视频问的是「最近谁发过一条标题带这个词的视频」，于是一个银发健康号
    只要在某条视频里顺带提一句「운동화」就会被捞进来；搜频道问的是「哪些频道本身就是
    干这个的」，YouTube 按频道名 + 频道简介 + 频道自填标签来排序，跑题号进不来。
    性价比也更高：100 units 直接换 50 个频道，而搜视频 100 units 换 50 条视频、
    去重后往往只剩 20-30 个频道。

    注意：频道搜索不支持 publishedAfter，也不支持 order=date，
    活跃度交给后面 verify_channel 判（它本来就在判）。
    """
    results: list[dict] = []
    seen = set()
    page_token = None

    while len(results) < max_results:
        params = {
            "part": "snippet",
            "q": keyword,
            "type": "channel",
            "maxResults": min(50, max_results - len(results)),
            "order": order,
            "regionCode": "KR",
            "relevanceLanguage": "ko",
        }
        if page_token:
            params["pageToken"] = page_token

        data = _get(f"{BASE_URL}/search", params, api_key, quota, 100, f"频道搜索: {keyword}")
        if not data:
            break

        for item in data.get("items", []):
            cid = (item.get("id") or {}).get("channelId")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            sn = item.get("snippet") or {}
            results.append({
                "channel_id": cid,
                "title": sn.get("title", ""),
                # 频道搜索的 snippet.description 就是频道简介，白送的垂类判据
                "description": sn.get("description", ""),
            })

        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return results


# ============================================================
# 垂类相关性闸门（0 配额）
#
# 专治「跑题号」：只因为某条视频顺带提了一句关键词就被捞进来的频道。
# 判据同样打在已经付费拿回来的免费文本上——channels.list 的频道名 + 频道简介，
# 以及 search.list 的视频标题。频道身份（名字 + 简介）里一个垂类词都没有，
# 又只是靠一条视频蹭进来的，基本可以确定不是这个垂类的博主。
# ============================================================

# 常见韩语垂类词的同族说法。搜运动화的人真正想找的博主，标题里写的往往是
# 스니커즈 / 러닝화 / 品牌名，而不是「운동화」这个原词——不挂同族词就会两头都漏。
VERTICAL_SYNONYMS = {
    "운동화": ["sneaker", "sneakers", "스니커즈", "신발", "슈즈", "shoes", "러닝화",
              "워킹화", "조깅화", "등산화", "슈테크", "리셀", "드로우", "신발리뷰",
              "나이키", "아디다스", "뉴발란스", "아식스", "호카", "온러닝", "살로몬",
              "반스", "컨버스", "데상트", "미즈노", "브룩스"],
    "네일": ["nail", "네일아트", "젤네일", "속눈썹", "페디큐어", "네일샵", "매니큐어"],
    "화장품": ["makeup", "메이크업", "뷰티", "cosmetic", "스킨케어", "기초화장"],
    "패션": ["fashion", "코디", "룩북", "스타일", "의류", "옷", "outfit", "데일리룩"],
    # 남성의류/여성의류 的判据刻意放宽：只要频道身份沾一点穿搭就算相关，不卡性别。
    # 卡性别会误杀「男女装都做」的博主；性别的精准度交给搜索变体（남자 코디/남친룩）
    # 去保证——搜回来的本来就是男的。
    "남성의류": ["남자", "남성", "남친룩", "맨즈", "의류", "옷", "코디", "패션",
               "fashion", "스타일", "룩북", "outfit", "데일리룩", "오오티디", "ootd"],
    "여성의류": ["여자", "여성", "여친룩", "의류", "옷", "코디", "패션", "fashion",
               "스타일", "룩북", "outfit", "데일리룩", "오오티디", "ootd"],
    "데일리룩": ["데일리", "daily", "코디", "룩북", "오오티디", "ootd", "outfit",
               "패션", "fashion", "스타일", "옷", "의류", "lookbook"],
    "가방": ["bag", "백", "mini bag", "토트백", "크로스백", "백팩"],
    "인테리어": ["interior", "집꾸미기", "홈스타일링", "가구", "소품", "방꾸미기"],
    "반려동물": ["고양이", "강아지", "반려묘", "반려견", "펫", "집사", "냥이", "멍이"],
    "문구": ["stationery", "필통", "다이어리", "스티커", "데스크", "공부"],
    "자취방": ["자취", "원룸", "자취생", "혼자 사는", "미니멀"],
}

# 直接当搜索词用的同族说法，按「最值得先搜」排序（前 N 个会被拿去搜）。
# 和上面 VERTICAL_SYNONYMS 分工不同：那张表是判跑题的判据，宁宽勿严，怕误杀真达人；
# 这张表是搜索词，宁准勿宽——搜出来就得对口，而且每个词都要花 100 units。
SEARCH_VARIANTS = {
    "운동화": ["스니커즈", "러닝화", "신발 리뷰", "슈테크", "나이키", "뉴발란스",
              "운동화 추천", "신발 언박싱", "호카", "아디다스"],
    "네일": ["젤네일", "네일아트", "셀프 네일", "네일 추천", "네일 시술", "속눈썹",
            "네일 디자인", "올리브영 네일"],
    "화장품": ["화장품 추천", "메이크업", "스킨케어", "화장품 리뷰", "올리브영 꿀템",
              "기초화장품", "데일리 메이크업", "색조 화장"],
    "패션": ["코디 추천", "룩북", "데일리룩", "하울", "스타일링", "OOTD",
            "옷 추천", "쇼핑하울"],
    "남성의류": ["남자 코디", "남친룩", "남성 패션", "맨즈 코디", "남자 옷 추천",
               "남자 스타일링", "남자 룩북", "남자 출근룩"],
    "여성의류": ["여자 코디", "여친룩", "여성 패션", "데일리룩", "룩북",
               "옷 하울", "여자 스타일링", "출근룩"],
    "데일리룩": ["데일리 코디", "룩북", "오오티디", "OOTD", "출근룩", "일상 코디",
               "코디 추천", "데일리 패션"],
    "가방": ["미니백", "토트백", "크로스백", "백팩", "데일리백", "왓츠인마이백",
            "가방 추천", "가방 하울"],
    "인테리어": ["집꾸미기", "방꾸미기", "원룸 인테리어", "홈스타일링", "가구 추천",
               "소품 추천", "자취방 꾸미기", "이사 브이로그"],
    "반려동물": ["고양이", "강아지", "펫용품", "반려묘", "반려견", "집사 브이로그",
               "강아지 용품", "펫테리어"],
    "문구": ["필통", "다이어리 꾸미기", "다이소 문구", "공부 브이로그", "문구 추천",
            "문구 언박싱", "데스크 꾸미기", "스티커"],
    "자취방": ["원룸", "자취생", "자취 브이로그", "자취 꿀템", "혼자 사는"],
}

# 词表外的单词兜底：挂通用内容形态后缀。不如精准同族词，但比只搜一个词强得多。
GENERIC_VARIANT_SUFFIXES = ["리뷰", "추천", "언박싱", "후기", "꿀템"]


def parse_extra_variants(raw: str) -> dict[str, list[str]]:
    """解析手填变体，格式：词=变体1|变体2;词2=变体3"""
    out: dict[str, list[str]] = {}
    for chunk in (raw or "").split(";"):
        if "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k = k.strip()
        vals = [x.strip() for x in v.split("|") if x.strip()]
        if k and vals:
            out[k] = vals
    return out


def expand_keyword(keyword: str, config: dict = None) -> list[str]:
    """
    返回实际要搜的词：母词在最前，同族变体在后（去重保序，最多 1 + variant_count 个）。
    variant_count=0 时只返回母词——行为与改动前完全一致，这是退路。

    三种情况：
      1. 整词命中表（운동화 / 남성의류…）→ 直接挂它的同族说法
      2. 短语里某个词命中（직장인 가방 추천 여자 里的 가방）→ 只把那个词换掉，其余原样保留。
         搜「직장인 미니백 추천 여자」比搜裸「미니백」对口得多。
         只用单词变体替换：短语再拼上多词变体会变成四五个词的怪查询，白花配额
      3. 都没命中：单词挂通用后缀（패딩 → 패딩 리뷰/추천/언박싱）；
         多词短语本来就已经很具体，不再扩——扩了只会跑偏
    """
    if config is None:
        config = DEFAULT_CONFIG
    kw = (keyword or "").strip()
    if not kw:
        return []
    try:
        n = int(config.get("variant_count", 5))
    except (TypeError, ValueError):
        n = 5
    out = [kw]
    if n <= 0:
        return out

    manual = parse_extra_variants(config.get("extra_variants", ""))
    low = kw.lower()
    cands: list[str] = []

    # 手填的最优先——填的人最懂自己要什么
    cands += list(manual.get(kw) or manual.get(low) or [])

    table = SEARCH_VARIANTS.get(kw) or SEARCH_VARIANTS.get(low)
    toks = [t for t in re.split(r"\s+", kw) if t]
    if table:
        cands += list(table)
    elif len(toks) > 1:
        hit = next(((i, t) for i, t in enumerate(toks)
                    if t in SEARCH_VARIANTS or t.lower() in SEARCH_VARIANTS
                    or t in manual or t.lower() in manual), None)
        if hit:
            i, t = hit
            syns = list(manual.get(t) or manual.get(t.lower()) or [])
            syns += list(SEARCH_VARIANTS.get(t) or SEARCH_VARIANTS.get(t.lower()) or [])
            for s in syns:
                if " " in s:                 # 只用单词变体替换，别拼出怪查询
                    continue
                swapped = list(toks)
                swapped[i] = s
                cands.append(" ".join(swapped))
    else:
        cands += [f"{kw} {sfx}" for sfx in GENERIC_VARIANT_SUFFIXES]

    seen = {low}
    for c in cands:
        if len(out) > n:
            break
        c = (c or "").strip()
        cl = c.lower()
        if not c or cl in seen:
            continue
        seen.add(cl)
        out.append(c)
    return out


def vertical_roots(keyword: str) -> set[str]:
    """把关键词拆成词根，并挂上同族说法。表里没有的词就用它自己——照样能判跑题。"""
    roots: set[str] = set()
    for tok in re.split(r"[\s\-/,]+", (keyword or "").strip()):
        tok = tok.strip()
        if len(tok) >= 2:
            roots.add(tok.lower())
            for s in VERTICAL_SYNONYMS.get(tok, []):
                roots.add(s.lower())
    return roots


def apply_vertical_gate(info: dict, roots: set[str], titles: list[str],
                        from_channel_search: bool) -> tuple[bool, str, list[str]]:
    """
    返回 (是否保留, 淘汰原因, 软标记列表)。

    只在三个条件同时成立时才硬淘汰，非常保守：
      1. 频道名 + 频道简介里一个垂类词都没有（频道身份与这个垂类无关）
      2. 这个频道不是频道搜索捞回来的（频道搜索已经由 YouTube 判过频道级相关性）
      3. 它的视频标题里最多只有 1 条命中垂类词（典型的「一条视频蹭一句」）
    简介为空时不判死——没证据就不动手，只打标记。
    """
    if not roots:
        return True, "", []

    name = info.get("channel_name") or ""
    desc = info.get("description") or ""
    ident = (name + " " + desc).lower()
    n_ident = sum(1 for r in roots if r in ident)
    if n_ident:
        return True, "", []

    tl = [t for t in (titles or [])[:10] if t]
    n_vid = sum(1 for t in tl if any(r in t.lower() for r in roots))

    if not desc.strip():
        return True, "", ["频道简介为空，无法判垂类（需人看）"]

    if not from_channel_search and n_vid <= 1:
        return False, (f"跑题号：频道身份不含垂类词，仅 {n_vid} 条视频蹭到"
                       f"（同族词 {len(roots)} 个全未命中）"), []

    return True, "", [f"频道简介未提垂类词，{n_vid} 条视频命中（需人看）"]


def search_and_verify(keyword: str, api_key: str, quota: QuotaTracker,
                      config: dict = None, db_records: list[dict] = None,
                      order: str = "date", status_cb=None,
                      on_hit=None) -> list[dict]:
    """
    完整流程：搜索（可翻页+Shorts专项+双排序）→ 提取频道 → 去重 → 验证 → 评分
    order: "date" 按时间（小博主更多）/ "relevance" 按相关性（更对口）
    status_cb: 可选回调 status_cb(str)，把进度实时传给界面显示
    on_hit: 可选回调 on_hit(dict)，每验证通过一个博主立刻单独交出去
            （界面层用它的目的是「边跑边记账」：搜索被中途打断时，
              已经挖到的人不会跟着一起丢）

    第二期起：不再需要人工指定垂类——这里先按中性相关度打分，
    界面层会用 AI 重新分析垂类/相关度并刷新评分。

    注意：这里不再按阈值丢人——所有验证通过的活跃频道都会返回，
    高分进主列表、低分进「待定区」由人工翻看，避免把潜力博主悄悄埋掉。
    """
    if config is None:
        config = DEFAULT_CONFIG
    if db_records is None:
        db_records = []

    def _say(msg: str):
        if status_cb:
            try:
                status_cb(msg)
            except Exception:
                pass

    min_subs = config.get("min_subs", 3000)
    max_subs = config.get("max_subs", 50000)
    results_per_keyword = int(config.get("results_per_keyword", 100))
    window_days = int(config.get("window_days", 90))
    shorts_mode = bool(config.get("shorts_mode", True))
    dual_order = bool(config.get("dual_order", True))
    shop_gate = bool(config.get("shop_gate", True))
    vertical_gate = bool(config.get("vertical_gate", True))
    recall_mode = str(config.get("recall_mode", "channel")).lower()
    channel_results = int(config.get("channel_results", 50))
    do_channel = recall_mode in ("both", "channel")
    do_video = recall_mode in ("both", "video")

    # Step 0: 把母词扩成一串搜索词（母词 + 同族变体）。variant_count=0 时就是母词一个，
    # 下面整段循环退化成改动前的单次搜索
    terms = expand_keyword(keyword, config)
    chan_pages = max(1, -(-channel_results // 50))
    root_video_cost = 0
    if do_video:
        root_video_cost = max(1, -(-results_per_keyword // 50)) * 100
        if shorts_mode:
            root_video_cost += 100
        if dual_order:
            root_video_cost += 100
    if len(terms) > 1:
        _say(f"搜索词扩展成 {len(terms)} 个（母词 ＋ {len(terms) - 1} 个同族词）："
             f"{' ／ '.join(terms)}")
        _say(f"预计搜索配额 {estimate_search_cost(config, keyword)}")

    # Step 1+2: 逐个搜索词召回
    #   母词：按 recall_mode 走（频道搜索 / 视频搜索 / 两张网都撒）
    #   变体：一律只走频道搜索——100 units 直接换 50 个「本身就是干这个的」频道，
    #         比搜视频省一半还更对口。搜视频问的是「最近谁发过一条提到这个词的视频」，
    #         于是银发健康号顺带提一句运动鞋就会混进来；搜频道问的是「哪些频道是干这个的」
    chan_hits: list[dict] = []
    videos: list[dict] = []
    per_term_stat: list[str] = []

    for ti, term in enumerate(terms):
        is_root = (ti == 0)
        # 变体永远要搜频道（哪怕母词设成「只搜视频」），所以那 100 units 一定要留出来
        need = chan_pages * 100 + (root_video_cost if is_root else 0)
        if not quota.can_afford(need):
            quota.last_error = quota.last_error or (
                f"配额不足，只搜了前 {ti}/{len(terms)} 个搜索词")
            break

        if do_channel or not is_root:
            _say(f"[{ti + 1}/{len(terms)}] 按频道搜索「{term}」（{chan_pages * 100} units）…")
            hits = search_channels(term, api_key, quota, max_results=channel_results)
            chan_hits.extend(hits)
            per_term_stat.append(f"{term}→{len(hits)}频道")

        if do_video and is_root:
            _say(f"[{ti + 1}/{len(terms)}] 按视频搜索母词「{term}」（最多 {results_per_keyword} 条）…")
            videos = search_videos(term, api_key, quota,
                                   max_results=results_per_keyword, order=order,
                                   window_days=window_days)
            n_root_videos = len(videos)

            # Shorts 专项——专门捞只做短视频的小博主
            if shorts_mode:
                shorts = search_videos(term, api_key, quota,
                                       max_results=50, order=order,
                                       window_days=window_days, shorts_only=True)
                videos = _merge_videos(videos, shorts)

            # 双排序——换一种排序再搜一遍，挖不同类型的频道
            if dual_order:
                other_order = "relevance" if order == "date" else "date"
                extra = search_videos(term, api_key, quota,
                                      max_results=50, order=other_order,
                                      window_days=window_days)
                videos = _merge_videos(videos, extra)
            per_term_stat.append(f"＋{len(videos) - n_root_videos}条(Shorts/双排序)")

    if not videos and not chan_hits:
        return []
    if per_term_stat:
        _say("各搜索词召回：" + "｜".join(per_term_stat))

    # 频道搜索内部已按词去重，跨词还会重复——from_channel_search 用 set，
    # 候选频道靠下面 titles_by_channel 的 dict 键天然去重
    from_channel_search = {c["channel_id"] for c in chan_hits}

    # Step 3: 合并候选频道，同时把视频标题按频道归堆
    # 标题是 search.list 已经付费带回来的字段，以前整列丢掉；两道闸门都要用它，0 额外配额
    titles_by_channel: dict[str, list[str]] = {}
    for v in videos:
        titles_by_channel.setdefault(v["channel_id"], []).append(v.get("title") or "")
    for c in chan_hits:                      # 频道搜索来的也要占位（可能一条视频都没匹配上）
        titles_by_channel.setdefault(c["channel_id"], [])
    channel_ids = list(titles_by_channel)    # dict 保序，与原来的 dict.fromkeys 等价
    roots = vertical_roots(keyword)
    n_chan = len(from_channel_search)
    n_video_only = len([c for c in channel_ids if c not in from_channel_search])
    _say(f"候选频道 {len(channel_ids)} 个（频道搜索 {n_chan} ＋ 仅视频搜索捞到 {n_video_only}）"
         f"｜垂类同族词 {len(roots)} 个")

    # Step 4: 去重过滤
    channel_ids = [cid for cid in channel_ids if not should_exclude(cid, db_records, config)]
    if not channel_ids:
        return []

    # Step 5: 批量获取频道信息（channels.list：1 unit / 最多 50 个频道，最划算的接口）
    _say(f"正在拉取 {len(channel_ids)} 个候选频道的资料…")
    channels = get_channels(channel_ids, api_key, quota)
    if not channels:
        return []

    # Step 6: 按订阅量初筛
    in_band = []
    for cid, info in channels.items():
        # country 不硬卡：韩国人海外建号很常见，硬卡会误杀，下面闸门只给它打标记
        if min_subs <= info["subscribers"] <= max_subs:
            in_band.append(info)

    # Step 7: 两道 0 配额闸门——在掏 2 units 做 verify 之前先杀一轮
    #   7a 垂类闸门：淘汰「只因为某条视频顺带提了一句关键词」就跑进来的号
    #   7b 店铺闸门：淘汰韩国本土的带货号 / 直播带货号
    # verify_channel 是原地 update 后返回同一个 dict，所以 gate_flags 能一路带到界面和网红库
    GATE_STATS.update(offtopic_dropped=[], shop_dropped=[], flagged=[], non_kr=0)

    def _flag(info, flags):
        if flags:
            info.setdefault("gate_flags", []).extend(flags)
            GATE_STATS["flagged"].append({
                "channel_id": info["channel_id"],
                "channel_name": info.get("channel_name", ""),
                "flags": flags,
            })
            if any(f.startswith("频道国家=") for f in flags):
                GATE_STATS["non_kr"] += 1

    survivors = in_band
    if vertical_gate and roots:
        survivors = []
        for info in in_band:
            keep, why, flags = apply_vertical_gate(
                info, roots, titles_by_channel.get(info["channel_id"], []),
                info["channel_id"] in from_channel_search)
            if not keep:
                GATE_STATS["offtopic_dropped"].append({
                    "channel_id": info["channel_id"],
                    "channel_name": info.get("channel_name", ""),
                    "subscribers": info.get("subscribers", 0),
                    "why": why,
                })
                continue
            _flag(info, flags)
            survivors.append(info)
        _say(f"垂类闸门（0 units）：{len(in_band)} → {len(survivors)}，"
             f"淘汰 {len(GATE_STATS['offtopic_dropped'])} 个跑题号")

    candidates = survivors
    if shop_gate:
        candidates = []
        for info in survivors:
            keep, why, flags = apply_shop_gate(
                info, titles_by_channel.get(info["channel_id"], []))
            if not keep:
                GATE_STATS["shop_dropped"].append({
                    "channel_id": info["channel_id"],
                    "channel_name": info.get("channel_name", ""),
                    "subscribers": info.get("subscribers", 0),
                    "why": why,
                })
                continue
            _flag(info, flags)
            candidates.append(info)
        n_drop = len(GATE_STATS["shop_dropped"])
        _say(f"店铺闸门（0 units）：淘汰 {n_drop} 个带货/直播号、"
             f"标记 {len(GATE_STATS['flagged'])} 个待人工看 → 省下约 "
             f"{2 * (n_drop + len(GATE_STATS['offtopic_dropped']))} units")

            
    # Step 8: 逐个验证活跃度 + 评分（全部保留，阈值分流交给界面）
    verified = []
    total = len(candidates)
    for i, ch in enumerate(candidates):
        if not quota.can_afford(3):
            quota.last_error = quota.last_error or "配额不足，部分候选频道未完成验证"
            break
        _say(f"正在逐个验证活跃度（{i + 1}/{total}）…")
        result = verify_channel(ch, api_key, quota, config)
        if result:
            result["scores"] = score_channel(result, config)
            result["search_keyword"] = keyword
            result["category"] = ""  # 垂类由 AI 在界面层回填
            verified.append(result)
            # 边跑边交账：界面层立刻记下这个人，中途被打断也不会丢
            if on_hit:
                try:
                    on_hit(result)
                except Exception:
                    pass

    # 按总分排序
    verified.sort(key=lambda x: x["scores"]["total"], reverse=True)
    return verified
