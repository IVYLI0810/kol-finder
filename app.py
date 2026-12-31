"""
KOL Finder - 韩国YouTube网红挖掘工具
Streamlit 主应用 v2.0
"""

import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import json
import re
import time
import html as html_lib
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import quote

import requests

from streamlit_local_storage import LocalStorage

# Streamlit 常驻进程不会重新 import 改过的本地模块（云端部署后 database 等
# 还是旧代码，新 app.py 调旧方法直接 TypeError）。改为按文件修改时间触发：
# 代码文件真的变了才热换；进程级锁串行化 reload（reload 非线程安全，
# 10 人共用时不能多个会话同时 reload）。
import importlib as _importlib
import os as _os
import threading as _threading
import database as _database_mod
import youtube_api as _youtube_mod
import ai_analyzer as _ai_mod
import naver_api as _naver_mod
_reload_lock = getattr(_database_mod, "_hot_reload_lock", None) or _threading.Lock()
_database_mod._hot_reload_lock = _reload_lock
with _reload_lock:
    for _m in (_database_mod, _youtube_mod, _ai_mod, _naver_mod):
        try:
            _disk_mtime = _os.path.getmtime(_m.__file__)
        except OSError:
            continue
        if getattr(_m, "_loaded_mtime", None) != _disk_mtime:
            _importlib.reload(_m)
            _m._loaded_mtime = _disk_mtime

# ---------- 浏览器记忆（API Key 只存在自己电脑上，不进数据库）----------
# 库自带的 LocalStorage.__init__ 里是 `while st.session_state[key] is None: sleep(0.1)`，
# 没有上限：组件 JS 一旦没加载出来（广告拦截 / 内网拦静态资源 / 标签页被挂起），
# 整轮脚本就永远卡在这一行，用户看到的是白屏转圈只能刷新。这里改成有界等待 + 明确告知。
try:
    from streamlit_local_storage import _st_local_storage as _ls_component
except Exception:                    # 库升级把私有名改了就退回原实现
    _ls_component = None


class _BrowserStore:
    WAIT_S = 1.5          # 单次最多等多久（正常情况组件几百毫秒就回话）
    DEAD_S = 90           # 判定“这台机器组件废了”之后，隔这么久再试一次

    def __init__(self, store_key):
        self.store_key = store_key
        self.cache_key = store_key + "__cache"      # 我们自己的一份镜像，不依赖组件键
        self.dead_key = store_key + "__dead"
        self.items = {}
        self.degraded = True
        try:
            self.items = dict(st.session_state.get(self.cache_key) or {})
        except Exception:
            pass
        if _ls_component is None:
            return
        self.degraded = self._dead()
        if not self.degraded:
            try:
                _ls_component(method="getAll", key=store_key, default={})
                if st.session_state.get(store_key) is None:
                    _end = time.time() + self.WAIT_S
                    while st.session_state.get(store_key) is None and time.time() < _end:
                        time.sleep(0.05)
                    if st.session_state.get(store_key) is None:
                        self._mark_dead()
                        self.degraded = True
                        return
            except Exception:          # 组件本身抛错也不能把整页带崩
                self._mark_dead()
                self.degraded = True
                return
        try:
            got = st.session_state.get(store_key)
            if isinstance(got, dict):
                self.items = dict(got)              # 组件回过话：以浏览器里的为准
            st.session_state[self.cache_key] = dict(self.items)
        except Exception:
            pass

    def _dead(self):
        try:
            return time.time() < float(st.session_state.get(self.dead_key) or 0)
        except Exception:
            return False

    def _mark_dead(self):
        try:
            st.session_state[self.dead_key] = time.time() + self.DEAD_S
        except Exception:
            pass

    def _push(self):
        try:
            st.session_state[self.cache_key] = dict(self.items)
            cur = st.session_state.get(self.store_key)
            if isinstance(cur, dict):
                cur.clear()
                cur.update(self.items)                  # 就地同步（和库的做法一致）
        except Exception:
            pass

    def getItem(self, item_key):
        return self.items.get(item_key)

    def setItem(self, item_key, item_value, key="set"):
        if not item_key or item_value in (None, "") or _ls_component is None or self.degraded:
            return False
        try:
            _ls_component(method="setItem", itemKey=item_key, itemValue=item_value, key=key)
        except Exception:
            return False
        self.items[item_key] = item_value
        self._push()
        return True

    def deleteItem(self, item_key, key="deleteItem"):
        # 用 eraseItem 而不是库的 deleteItem：后者只改内存值，浏览器里还留着，
        # 点「忘掉」后一刷新 Key 又回来了
        if not item_key or _ls_component is None or self.degraded:
            return False
        try:
            _ls_component(method="eraseItem", itemKey=item_key, key=key, default=None)
        except Exception:
            return False
        self.items.pop(item_key, None)
        self._push()
        return True


def _browser_store(store_key):
    """优先用有界等待的封装；封装不可用时退回库实现（宁可慢，不要报错）"""
    if _ls_component is not None:
        return _BrowserStore(store_key)
    return LocalStorage(key=store_key)


def _ls_degraded():
    """本轮渲染里是否出现过“浏览器记忆组件没回话”"""
    try:
        now = time.time()
        return any(k.endswith("__dead") and now < float(v or 0)
                   for k, v in st.session_state.items())
    except Exception:
        return False


def _ls_note(what: str):
    """组件没响应时明说，别让用户以为点「记住」就存上了"""
    if _ls_degraded():
        st.caption(f"⚠️ 本机浏览器记忆这次没加载出来（广告拦截/网络拦静态资源）：{what} 照常能用，"
                   "但「记住/忘掉」不会生效，刷新后需要重新粘贴。")


from youtube_api import (
    QuotaTracker, search_and_verify, get_channels, verify_channel,
    score_channel, search_videos, should_exclude, resolve_channel_ids,
    CATEGORY_KEYWORDS, VALUE_KEYWORDS, DEFAULT_CONFIG, estimate_search_cost,
    split_main_pending, split_line_date, split_line_meta, parse_import_excel,
)
from ai_analyzer import (analyze_channels, ai_ready, AI_CATEGORY_TABLE, CATEGORY_EN_MAP, DASHSCOPE_MODEL,
                         AI_CLASSIFY_MODEL, AI_CONCURRENCY,
                         CONTENT_CATEGORY_TABLE, generate_keywords, generate_bd_email_ai)
from naver_api import (naver_ready, mine_by_keyword, resolve_manual_list, naver_scores,
                       refresh_naver_record, get_blog_stats, parse_blog_id)


def _cat_export_label(cat) -> str:
    """垂类导出标签：韩文垂类 → 「韩文（英文官方名）」；非标准垂类（老中文垂类等）原样返回"""
    cat = str(cat or "").strip()
    en = CATEGORY_EN_MAP.get(cat, "")
    return f"{cat}（{en}）" if en else cat

_XLSX_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _xlsx_df(rows) -> "pd.DataFrame":
    """导出用的 DataFrame。YouTube 频道简介/视频标题里偶尔混着控制字符，openpyxl 一碰到
    就抛 IllegalCharacterError，整张表导不出来（页面直接崩）；这里在进表之前逐格抹掉，
    顺带把超长格子截到 Excel 的 32767 字符上限。
    清洗放在建 DataFrame 之前：新版 pandas 的字符串列不是 object dtype，
    建完表再按 dtype 挑列会漏掉真正带脏字符的那几列。"""
    return pd.DataFrame([{k: (_XLSX_ILLEGAL.sub("", v)[:32767] if isinstance(v, str) else v)
                          for k, v in r.items()} for r in rows])

# ============================================================
# 团队公共库配置（写死在代码里，所有人共用，不用每次填）
# Supabase 的 anon key 是设计成可以公开的，只能读写咱们建的表，放心。
# ============================================================
SUPABASE_URL = "https://webjrwzorxxlqrcrrnro.supabase.co"
SUPABASE_KEY = "sb_publishable_WunuU4P8Vm3TkVN_FraIHA_YPmnYLU9"  # 团队公共key（2026-12 数据库上锁后换的新钥匙）

# ============================================================
# 页面配置
# ============================================================

st.set_page_config(
    page_title="KOL Finder",
    page_icon="🔍",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ============================================================
# 低饱和毛玻璃风样式（雾感粉 · 毛玻璃 · 星星闪烁）
# ============================================================

st.markdown("""
<style>
    /* ============================================================
       苹果风（对标 apple.com）
       不引任何外部资源：字体走系统栈，图标走 emoji/SVG，
       国内网络下不会白屏等字体。
       所有类名与改动前完全一致，HTML 结构无需跟着改。
       ============================================================ */

    :root {
        /* 底色：浅灰页面 + 白色卡片，跟苹果官网的分区节奏一致 */
        --kf-bg:        #f5f5f7;
        --kf-surface:   #ffffff;
        --kf-inset:     #fbfbfd;
        --kf-ink:       #1d1d1f;
        --kf-ink-2:     #6e6e73;
        --kf-ink-3:     #86868b;
        /* 发丝线：苹果不用粗描边，全靠 1px 低对比度细线分层 */
        --kf-hair:      rgba(0, 0, 0, 0.10);
        --kf-hair-soft: rgba(0, 0, 0, 0.06);
        --kf-accent:    #0071e3;
        --kf-accent-hi: #0077ed;
        --kf-accent-dk: #0060c0;
        --kf-ok:        #248a3d;
        --kf-warn:      #8a5200;
        --kf-bad:       #c1271d;
        --kf-violet:    #6b3fa0;
        /* 软投影：两层叠加，近处压边远处托底，替代原来的硬黑阴影 */
        --kf-shadow-s:  0 1px 2px rgba(0,0,0,.04);
        --kf-shadow-m:  0 1px 2px rgba(0,0,0,.04), 0 8px 24px rgba(0,0,0,.055);
        --kf-shadow-l:  0 1px 2px rgba(0,0,0,.04), 0 14px 40px rgba(0,0,0,.085);
        --kf-ring:      0 0 0 3.5px rgba(0,113,227,.18);
        --kf-ease:      cubic-bezier(0.28, 0.11, 0.32, 1);
        --kf-font:      -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Helvetica Neue',
                        'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
        --kf-font-d:    -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'SF Pro Text',
                        'Helvetica Neue', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;
    }

    /* 主屏(1470)下仍是 16px 不变；接外接大屏(2560)时按比例放大到 19px，
       这样两个屏幕上的物理视觉尺寸一致，不会大屏上字变小。
       密集列表/卡片里的字号是 px 写死的，不受这里影响。 */
    html { font-size: clamp(16px, 1.05vw, 19px); }

    /* ---------- 全局底色 ---------- */
    .stApp {
        background: var(--kf-bg);
        background-attachment: fixed;
    }
    footer { visibility: hidden; }

    /* ---------- 主内容区：灰底上的一张白卡片 ----------
       苹果的节奏是「浅灰页面 + 白色内容面」。之前主内容直接摊在灰底上，
       控件像飘在空中，整页显得空、散、没做完。
       这里把 Streamlit 的主容器变成一张居中的白色圆角卡片承托全部内容。 */
    [data-testid="stMainBlockContainer"] {
        background: var(--kf-surface) !important;
        border: 1px solid var(--kf-hair-soft);
        border-radius: 24px;
        box-shadow: var(--kf-shadow-m);
        max-width: 1240px !important;
        margin: 28px auto 56px !important;
        padding: 8px clamp(24px, 3.4vw, 56px) 64px !important;
    }

    /* ---------- 弹窗遮罩 ---------- */
    .stDialog {
        background: rgba(0, 0, 0, 0.40) !important;
        -webkit-backdrop-filter: blur(3px);
        backdrop-filter: blur(3px);
    }

    /* ---------- 字体与标题阶梯 ----------
       苹果大字的关键是「字重 600 + 字距收紧」，不是加粗到 800。
       用 clamp 让标题在不同屏宽下视觉尺寸一致。

       ⚠️ 必须带 !important：Streamlit 用 emotion 生成的哈希类名
       （.st-emotion-cache-xxxx）选中 h1~h4，类选择器特异性 0,1,0
       压过裸标签的 0,0,1。emotion 不会输出 !important，所以裸标签
       加上 !important 就能稳赢，且不受哈希类名跨版本变化影响。
       （改动前的旧 CSS 没加，标题其实一直是 Streamlit 默认的 Source Sans 28px。） */
    h1, h2, h3, h4 {
        font-family: var(--kf-font-d) !important;
        color: var(--kf-ink) !important;
        font-weight: 600 !important;
    }
    h1 { font-size: clamp(26px, 2.9vw, 34px) !important; line-height: 1.12 !important; letter-spacing: -0.024em !important; }
    h2 { font-size: clamp(21px, 2.3vw, 27px) !important; line-height: 1.16 !important; letter-spacing: -0.022em !important; }
    h3 { font-size: clamp(18px, 1.8vw, 21px) !important; line-height: 1.22 !important; letter-spacing: -0.018em !important; }
    h4 { font-size: clamp(16px, 1.5vw, 18px) !important; line-height: 1.28 !important; letter-spacing: -0.016em !important; }

    html, body { font-family: var(--kf-font); }
    p, span, div, label, td, th, a, li {
        font-family: var(--kf-font);
    }

    /* ---------- 顶部 hero：去掉星星和黄投影，改成克制的大标题 ---------- */
    .app-hero { text-align: center; padding: clamp(18px, 3vh, 38px) 0 10px; position: relative; }
    .app-hero .hero-logo {
        width: 58px; height: 58px; margin: 0 auto 18px; border-radius: 16px;
        background: linear-gradient(150deg, #1d1d1f 0%, #48484d 100%);
        color: #ffffff; display: flex; align-items: center; justify-content: center;
        font-size: 25px; border: none;
        box-shadow: 0 2px 6px rgba(0,0,0,.16), 0 10px 26px rgba(0,0,0,.13);
    }
    .app-hero .hero-title {
        font-size: clamp(34px, 4.6vw, 52px); font-weight: 600; color: var(--kf-ink);
        margin: 0 0 12px;
        font-family: var(--kf-font-d);
        letter-spacing: -0.028em; line-height: 1.05;
        text-shadow: none;
    }
    .app-hero .hero-sub {
        font-size: clamp(14px, 1.25vw, 17px); color: var(--kf-ink-2);
        font-weight: 400; margin: 0; letter-spacing: -0.008em; line-height: 1.45;
    }

    /* ---------- 频道卡片：白底 + 发丝线 + 软投影 ---------- */
    .channel-card {
        background: var(--kf-surface);
        border: 1px solid var(--kf-hair); border-radius: 18px; padding: 24px 28px;
        margin-bottom: 16px; box-shadow: var(--kf-shadow-m);
        transition: box-shadow .5s var(--kf-ease), transform .5s var(--kf-ease);
    }
    .channel-card:hover { box-shadow: var(--kf-shadow-l); transform: translateY(-2px); }

    .card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 16px; }
    .card-name {
        font-size: clamp(17px, 1.6vw, 20px); font-weight: 600; color: var(--kf-ink);
        letter-spacing: -0.018em; line-height: 1.3;
        font-family: var(--kf-font-d);
    }
    .card-links { text-align: right; white-space: nowrap; }
    .card-links a { font-size: 14px; font-weight: 400; text-decoration: none; letter-spacing: -0.01em; }
    .card-links a:hover { text-decoration: underline; }
    .card-links .link-home { color: var(--kf-accent); }
    .card-links .link-about { color: var(--kf-ink-2); }

    .rank-circle {
        display: inline-flex; align-items: center; justify-content: center;
        width: 30px; height: 30px; border-radius: 50%; font-size: 13px; font-weight: 600;
        background: var(--kf-bg); color: var(--kf-ink-2); margin-right: 11px; flex-shrink: 0;
        border: none; letter-spacing: 0;
        font-variant-numeric: tabular-nums;
    }

    /* ---------- 评分：蓝=高分 / 浅蓝=中 / 灰=低 ---------- */
    .score-badge {
        display: inline-block; padding: 7px 15px; border-radius: 980px;
        font-size: 16px; font-weight: 600; line-height: 1; border: none;
        letter-spacing: -0.02em; font-variant-numeric: tabular-nums;
    }
    .score-high { background: var(--kf-accent); color: #fff; }
    .score-mid { background: rgba(0,113,227,.10); color: var(--kf-accent-dk); }
    .score-low { background: rgba(0,0,0,.055); color: var(--kf-ink-2); }

    /* ---------- 标签：统一胶囊，用底色深浅区分权重，不再用粗描边 ---------- */
    .tag-row { display: flex; gap: 7px; flex-wrap: wrap; margin-bottom: 16px; }
    .cat-tag {
        display: inline-block; padding: 4px 12px; border-radius: 980px;
        font-size: 12.5px; font-weight: 500; background: rgba(0,113,227,.10); color: var(--kf-accent-dk);
        border: none; letter-spacing: -0.005em;
    }
    .commercial-badge {
        display: inline-block; padding: 4px 12px; border-radius: 980px;
        font-size: 12.5px; font-weight: 500; background: rgba(255,149,0,.15); color: var(--kf-warn);
        border: none; letter-spacing: -0.005em;
    }
    .rel-badge {
        display: inline-block; padding: 4px 12px; border-radius: 980px;
        font-size: 12.5px; font-weight: 500; background: var(--kf-surface); color: var(--kf-accent);
        border: 1px solid rgba(0,113,227,.30); letter-spacing: -0.005em;
    }
    /* AI 判定的标签用紫色调，跟人工确认的区分开 */
    .ai-tag {
        display: inline-block; padding: 4px 12px; border-radius: 980px;
        font-size: 12.5px; font-weight: 500; background: rgba(107,63,160,.09); color: var(--kf-violet);
        border: none; letter-spacing: -0.005em;
    }

    /* ---------- 数据条：去掉四个彩色盒子，改成「小标签 + 数值 + 发丝竖线」 ----------
       .stat-p1~p4 保留但统一成同一副样子，这样 HTML 不用改。 */
    .stat-grid {
        display: flex; gap: 0; flex-wrap: wrap; margin-bottom: 16px;
        background: var(--kf-inset); border: 1px solid var(--kf-hair-soft);
        border-radius: 13px; padding: 4px 0; overflow: hidden;
    }
    .stat-pill {
        flex: 1; min-width: 108px; border-radius: 0; padding: 10px 16px;
        font-size: clamp(14px, 1.2vw, 16px); font-weight: 600; color: var(--kf-ink);
        border: none; border-left: 1px solid var(--kf-hair-soft);
        letter-spacing: -0.015em; font-variant-numeric: tabular-nums;
    }
    .stat-pill:first-child { border-left: none; }
    .stat-pill .k {
        display: block; font-size: 11.5px; font-weight: 400; color: var(--kf-ink-3);
        margin-top: 3px; letter-spacing: 0;
    }
    .stat-p1, .stat-p2, .stat-p3, .stat-p4 { background: transparent; }

    .email-line { font-size: 14px; color: var(--kf-ink); margin-bottom: 7px; }
    .email-line .email-chip {
        display: inline-block; font-weight: 500; background: var(--kf-bg); color: var(--kf-ink);
        padding: 5px 13px; border-radius: 980px; border: 1px solid var(--kf-hair);
        font-size: 13px; letter-spacing: -0.01em;
    }
    .titles-line { font-size: 13px; color: var(--kf-ink-2); margin-top: 7px; line-height: 1.6; font-weight: 400; }
    .score-detail-line { font-size: 12px; color: var(--kf-ink-3); margin-top: 5px; }

    .thumb-row { display: flex; gap: 10px; margin-top: 14px; overflow-x: auto; }
    .thumb-item { flex-shrink: 0; text-align: center; }
    .thumb-item img {
        width: 132px; height: 74px; object-fit: cover; border-radius: 11px;
        border: 1px solid var(--kf-hair-soft);
    }
    .thumb-item span { font-size: 11px; color: var(--kf-ink-3); display: block; margin-top: 5px; font-weight: 400; }

    /* ---------- 状态标签：蓝(新)→琥珀(已联系)→绿(已引入)→红(已拒绝)→灰(已淘汰) ---------- */
    .status-tag {
        display: inline-block; padding: 3px 11px; border-radius: 980px;
        font-size: 12px; font-weight: 500; border: none; letter-spacing: -0.005em;
    }
    .status-new { background: rgba(0,113,227,.10); color: var(--kf-accent-dk); }
    .status-emailed { background: rgba(255,149,0,.15); color: var(--kf-warn); }
    .status-onboard { background: rgba(52,199,89,.15); color: var(--kf-ok); }
    .status-reject { background: rgba(255,59,48,.10); color: var(--kf-bad); }
    .status-elim { background: rgba(0,0,0,.055); color: var(--kf-ink-2); }
    .status-date {
        font-size: 11px; color: var(--kf-ink-3); font-weight: 400;
        margin-top: 5px; line-height: 1.25; font-variant-numeric: tabular-nums;
    }

    /* ---------- 网红库三列小卡片 ----------
       原理不变：卡片容器内第一个元素是隐藏的 .kol-card-marker，
       用 :has() 选中"直接子级含该标记"的容器。 */
    .kol-card-marker { display: none; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) {
        background: var(--kf-surface);
        border: 1px solid var(--kf-hair); border-radius: 16px;
        box-shadow: var(--kf-shadow-s);
        padding: 14px;
        transition: box-shadow .5s var(--kf-ease);
    }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker):hover {
        box-shadow: var(--kf-shadow-m);
    }
    /* 字号沿用改动前的紧凑值：三列窄卡片里放大就会挤，
       而且列表行的 -8px 垂直补偿是按这些字号算出来的，动了会错位。 */
    .kol-name { font-size: 14px; font-weight: 600; color: var(--kf-ink); line-height: 1.3; word-break: break-word; letter-spacing: -0.015em; }
    .kol-home { font-size: 12px; font-weight: 400; color: var(--kf-accent); text-decoration: none; white-space: nowrap; }
    .kol-home:hover { text-decoration: underline; }
    .kol-tags { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 8px; }
    .kol-stats { font-size: 11.5px; color: var(--kf-ink); margin-top: 8px; font-weight: 500; font-variant-numeric: tabular-nums; }
    .kol-sub { font-size: 11px; color: var(--kf-ink-2); margin-top: 8px; font-weight: 400; }
    .kol-email { margin-top: 8px; font-size: 12px; }
    .kol-email .email-chip { font-size: 11px; padding: 3px 10px; }
    .kol-notes { font-size: 11px; color: var(--kf-ink-2); margin-top: 6px; font-weight: 400; word-break: break-word; }
    .kol-divider { border: none !important; border-top: 1px solid var(--kf-hair-soft) !important; opacity: 1 !important; margin: 8px 0; }

    /* ---------- 卡片紧凑化 ---------- */
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) { gap: 8px; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) > .element-container { margin: 0 !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) [data-testid="stHorizontalBlock"] { margin: 0 !important; gap: 8px; }
    /* Streamlit 给 markdown 里的 hr 默认 32px 上下外边距，必须用卡片作用域压回 */
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) hr.kol-divider { margin: 8px 0 !important; }
    /* 卡片内控件统一高度：图标按钮必须宽高都锁定才是正圆 */
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) [data-testid="stSelectbox"] [role="group"],
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) div[data-baseweb="select"] > div { min-height: 40px !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) .stTextInput input { height: 40px !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) .stButton button[data-testid="stBaseButton-primary"] { width: 40px !important; height: 40px !important; min-height: 40px !important; }

    /* ---------- 卡片模式三列：整体再收一号 ---------- */
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) { padding: 13px; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) [data-testid="stSelectbox"] [role="group"],
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) div[data-baseweb="select"] > div { min-height: 34px !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) .stTextInput input { height: 34px !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) .stButton button[data-testid="stBaseButton-primary"] { width: 32px !important; height: 32px !important; min-height: 32px !important; font-size: 13px !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker) .stButton button:not([data-testid="stBaseButton-primary"]) { height: 34px !important; min-height: 34px !important; font-size: 12.5px !important; white-space: nowrap !important; }

    /* ---------- 列表模式：一行一个博主 ---------- */
    .kol-row-marker { display: none; }
    /* ---------- 关键词分组行：胶囊 segmented，白底=选中 / 透明=未选中 ---------- */
    .kwgroup-marker { display: none; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kwgroup-marker) .stButton button[data-testid="stBaseButton-primary"] {
        width: 100% !important; height: 42px !important; min-height: 42px !important;
        border-radius: 980px !important; padding: 0 12px !important;
        background: var(--kf-ink) !important; color: #fff !important;
        box-shadow: var(--kf-shadow-s) !important;
    }
    [data-testid="stVerticalBlock"]:has(> .element-container .kwgroup-marker) .stButton button:not([data-testid="stBaseButton-primary"]) {
        background: var(--kf-surface) !important; color: var(--kf-ink) !important;
    }
    [data-testid="stVerticalBlock"]:has(> .element-container .kwgroup-marker) .stButton button:not([data-testid="stBaseButton-primary"]):hover {
        background: rgba(0,113,227,.08) !important; color: var(--kf-accent-dk) !important;
    }
    /* ---------- 列表 = 一张白卡 + 发丝线分隔，不是 N 个漂浮盒子 ----------
       外层容器（直接装着所有行的那个 stVerticalBlock）变成白卡，
       行本身去掉边框圆角投影，只留一条发丝线分隔，悬停整行浅灰高亮。
       嵌套 :has() 需要 Chrome 105+，Streamlit Cloud 的受众没问题。 */
    [data-testid="stVerticalBlock"]:has(> .element-container [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker)) {
        background: var(--kf-surface);
        border: 1px solid var(--kf-hair-soft);
        border-radius: 16px;
        box-shadow: var(--kf-shadow-s);
        padding: 4px 0;
        overflow: hidden;
    }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) {
        background: transparent;
        border: none; border-radius: 0; box-shadow: none;
        border-top: 1px solid var(--kf-hair-soft);
        padding: 10px 18px;
        gap: 0 !important;
        transition: background-color .25s var(--kf-ease);
    }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker):hover {
        background: var(--kf-inset); box-shadow: none;
    }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) > .element-container { margin: 0 !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) [data-testid="stHorizontalBlock"] { margin: 0 !important; gap: 10px; align-items: center !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) [data-testid="stHorizontalBlock"] [data-testid="stVerticalBlock"] { justify-content: center !important; }
    /* 上下居中补偿：Streamlit 把文字格子锁成单行高，而"昵称+邮箱"是两行，
       多出的内容向下溢出。这里只把 .stMarkdown 上移 8px 补偿。
       千万不能加在 stHorizontalBlock 上——按钮列里还嵌套了一个小横向区块，会被移两次。
       这个 -8px 是按下面 .row-name(13px)/.row-email(10.5px) 的字号算出来的，
       改字号就要跟着微调。 */
    /* 主体五格网格：所有行共用同一套列宽，列对齐由 CSS 保证。
       旧的 -8px 上移补偿是给「多个 st.columns 各自顶格」 era 打的补丁，
       换成 grid + 整行垂直居中后不再需要，留着反而错位。 */
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) .stMarkdown { transform: none; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) .stMarkdown p { margin: 0 !important; line-height: 1.25; }
    .rowgrid {
        display: grid;
        grid-template-columns: minmax(150px, 2.2fr) minmax(110px, 1.4fr) 88px 58px minmax(72px, 0.9fr);
        gap: 14px; align-items: center;
    }
    .rowgrid .rg-name { min-width: 0; }
    .rowgrid .rg-cats { display: flex; flex-direction: column; gap: 3px; align-items: flex-start; }
    .rowgrid .rg-num, .rowgrid .rg-who { white-space: nowrap; }
    .row-name a { font-size: 13px; font-weight: 600; color: var(--kf-ink); text-decoration: none; letter-spacing: -0.015em; }
    .row-name a:hover { color: var(--kf-accent); }
    .row-email { font-size: 10.5px; color: var(--kf-ink-3); word-break: break-all; }
    .row-num { font-size: 12px; color: var(--kf-ink); font-weight: 500; font-variant-numeric: tabular-nums; }
    .row-who { font-size: 11.5px; color: var(--kf-ink-2); font-weight: 400; }
    .row-cat { font-size: 10px !important; padding: 2px 8px !important; }
    /* 行内控件缩小：下拉 28px、圆钮 24px、邮件按钮 24px */
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) [data-testid="stSelectbox"] [role="group"],
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) div[data-baseweb="select"] > div { min-height: 28px !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) .stButton button[data-testid="stBaseButton-primary"] { width: 24px !important; height: 24px !important; min-height: 24px !important; font-size: 11px !important; padding: 0 !important; }
    [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker) .stButton button:not([data-testid="stBaseButton-primary"]) { height: 26px !important; min-height: 26px !important; font-size: 11px !important; padding: 0 10px !important; white-space: nowrap !important; }

    /* ---------- 侧边栏：毛玻璃（苹果导航的同款配方） ---------- */
    section[data-testid="stSidebar"] {
        background-color: rgba(255, 255, 255, 0.72);
        -webkit-backdrop-filter: saturate(180%) blur(20px);
        backdrop-filter: saturate(180%) blur(20px);
        border-right: 1px solid var(--kf-hair-soft);
    }
    section[data-testid="stSidebar"] > div:first-child { background: transparent; }
    section[data-testid="stSidebar"] .stFormSubmitButton button { padding: 0 !important; }

    /* ---------- 按钮层级：一屏只留一个实心蓝 ----------
       实心蓝 = 主行动点（搜索/批量，即 form 提交按钮）。
       普通 st.button 一律「白底 + 蓝字 + 发丝线」的安静胶囊，
       否则翻页/全选/邮件/刷新全蓝，等于没有层级，观感立刻廉价。
       注意：1.60 里 button 被 tooltip span 包了三层，必须用后代选择器（空格），
       用 > 会完全匹配不到！ ---------- */
    .stButton button, .stDownloadButton button {
        border-radius: 980px !important; height: 42px; padding: 0 22px;
        font-weight: 400; font-family: var(--kf-font);
        font-size: 15px; letter-spacing: -0.014em; white-space: nowrap;
        border: 1px solid var(--kf-hair) !important;
        background: var(--kf-surface) !important;
        color: var(--kf-accent) !important;
        box-shadow: none;
        transition: background-color .3s var(--kf-ease), transform .3s var(--kf-ease),
                    box-shadow .3s var(--kf-ease), border-color .3s var(--kf-ease);
        display: inline-flex; align-items: center; justify-content: center;
    }
    .stButton button p, .stDownloadButton button p { margin: 0; color: inherit; }
    .stButton button:hover, .stDownloadButton button:hover {
        background: rgba(0,113,227,.06) !important; color: var(--kf-accent-dk) !important;
        border-color: rgba(0,113,227,.35) !important;
        box-shadow: none;
    }
    .stButton button:active, .stDownloadButton button:active {
        transform: scale(.97); box-shadow: none !important;
    }
    /* 主行动点：form 提交按钮（搜索 / 批量）才是实心蓝 */
    .stFormSubmitButton button {
        border-radius: 980px !important; height: 42px; padding: 0 22px;
        font-weight: 400; font-family: var(--kf-font);
        font-size: 15px; letter-spacing: -0.014em; white-space: nowrap;
        border: none !important;
        background: var(--kf-accent) !important;
        color: #fff !important;
        box-shadow: none;
        transition: background-color .3s var(--kf-ease), transform .3s var(--kf-ease),
                    box-shadow .3s var(--kf-ease);
        display: inline-flex; align-items: center; justify-content: center;
    }
    .stFormSubmitButton button p { margin: 0; color: inherit; }
    .stFormSubmitButton button:hover {
        background: var(--kf-accent-hi) !important; color: #fff !important;
        box-shadow: 0 4px 14px rgba(0,113,227,.26);
    }
    .stFormSubmitButton button:active {
        transform: scale(.97); box-shadow: none !important;
    }
    /* ---------- 图标按钮（🔄/🗑/×）：浅灰圆形，悬停变蓝 ---------- */
    .stButton button[data-testid="stBaseButton-primary"] {
        width: 42px !important; height: 42px !important; padding: 0 !important;
        border-radius: 50% !important;
        background: rgba(0,0,0,.055) !important;
        color: var(--kf-ink-2) !important; border: none !important;
        box-shadow: none;
    }
    .stButton button[data-testid="stBaseButton-primary"]:hover {
        background: rgba(0,113,227,.12) !important; color: var(--kf-accent-dk) !important;
        box-shadow: none;
    }
    .stButton button[data-testid="stBaseButton-primary"]:active {
        transform: scale(.93); box-shadow: none !important;
    }

    /* ---------- Tabs：macOS/iOS 分段控件（灰槽 + 白色浮起选中项） ----------
       分段控件必须是紧凑居中的一小条；通栏拉满会变成「水泥板」。 */
    .stTabs [role="tablist"] {
        gap: 2px; border-bottom: none;
        background: rgba(0,0,0,.055);
        border-radius: 12px;
        padding: 3px;
        display: flex;
        max-width: 860px;
        margin: 0 auto 26px;
    }
    .stTabs [role="tab"] {
        flex: 1 1 0;
        white-space: nowrap;
        border-radius: 9px !important; padding: 9px 4px !important;
        font-weight: 500; font-size: 14px; letter-spacing: -0.014em;
        font-family: var(--kf-font);
        background: transparent !important;
        color: var(--kf-ink-2) !important; border: none !important;
        justify-content: center;
        box-shadow: none;
        transition: background-color .35s var(--kf-ease), color .35s var(--kf-ease),
                    box-shadow .35s var(--kf-ease);
    }
    .stTabs [role="tab"]:hover { background: rgba(0,0,0,.045) !important; color: var(--kf-ink) !important; }
    .stTabs [role="tab"][aria-selected="true"] {
        background: var(--kf-surface) !important;
        color: var(--kf-ink) !important;
        font-weight: 600;
        box-shadow: 0 1px 2px rgba(0,0,0,.10), 0 1px 3px rgba(0,0,0,.06);
    }
    .stTabs [role="tab"] p { color: inherit; }
    /* 隐藏默认下划线指示器（1.60 新结构） */
    .stTabs .react-aria-SelectionIndicator { display: none !important; }

    /* ---------- 指标卡 ---------- */
    div[data-testid="stMetric"] {
        background: var(--kf-surface);
        border: 1px solid var(--kf-hair); border-radius: 15px; padding: 17px 20px;
        box-shadow: var(--kf-shadow-s);
    }
    div[data-testid="stMetricLabel"] { color: var(--kf-ink-3); font-weight: 400; font-size: 12.5px; letter-spacing: -0.005em; }
    div[data-testid="stMetricValue"] {
        color: var(--kf-ink); font-weight: 600;
        font-size: clamp(24px, 2.5vw, 32px); letter-spacing: -0.024em;
        font-family: var(--kf-font-d);
        font-variant-numeric: tabular-nums;
    }

    /* ---------- 输入框/数字框：白底 + 发丝线，聚焦时蓝色光环 ---------- */
    .stTextInput input, .stNumberInput input {
        border-radius: 10px !important; height: 42px;
        border: 1px solid var(--kf-hair) !important; background: var(--kf-surface) !important;
        box-shadow: none; font-weight: 400; font-size: 15px; letter-spacing: -0.012em;
        color: var(--kf-ink);
        transition: border-color .3s var(--kf-ease), box-shadow .3s var(--kf-ease);
    }
    .stTextArea textarea {
        border-radius: 12px !important;
        border: 1px solid var(--kf-hair) !important; background: var(--kf-surface) !important;
        box-shadow: none; font-size: 15px; letter-spacing: -0.012em; color: var(--kf-ink);
        transition: border-color .3s var(--kf-ease), box-shadow .3s var(--kf-ease);
    }
    .stTextInput input:focus, .stNumberInput input:focus, .stTextArea textarea:focus {
        border-color: var(--kf-accent) !important; box-shadow: var(--kf-ring);
    }
    /* 数字框：隐藏 −/+ 按钮（1.60 改名为 stNumberInputStepUp/Down） */
    [data-testid="stNumberInputStepUp"], [data-testid="stNumberInputStepDown"] {
        display: none !important;
    }
    .stNumberInput input { padding-right: 20px !important; }
    /* ---------- 密码框（API Key）：描边画在外层容器上，
       这样右侧眼睛图标也圈进同一个胶囊，不会断裂。 ---------- */
    [data-testid="stTextInputRootElement"]:has(input[type="password"]) {
        border: 1px solid var(--kf-hair) !important; border-radius: 10px !important;
        background: var(--kf-surface) !important; box-shadow: none;
        height: 42px; align-items: center;
        transition: border-color .3s var(--kf-ease), box-shadow .3s var(--kf-ease);
    }
    [data-testid="stTextInputRootElement"]:has(input[type="password"]) input {
        border: none !important; box-shadow: none !important;
        background: transparent !important; border-radius: 0 !important;
        height: 38px !important;
    }
    [data-testid="stTextInputRootElement"]:has(input[type="password"]):focus-within {
        border-color: var(--kf-accent) !important; box-shadow: var(--kf-ring);
    }
    /* ---------- 下拉框/多选框（1.60 React Aria 结构） ---------- */
    [data-testid="stSelectbox"] [role="group"],
    [data-testid="stMultiSelect"] [role="group"],
    div[data-baseweb="select"] > div {
        border-radius: 10px !important; min-height: 42px;
        border: 1px solid var(--kf-hair) !important; background: var(--kf-surface) !important;
        box-shadow: none; font-weight: 400; font-size: 15px; letter-spacing: -0.012em;
        color: var(--kf-ink);
        transition: border-color .3s var(--kf-ease), box-shadow .3s var(--kf-ease);
    }
    div[data-baseweb="popover"] > ul {
        border-radius: 13px; border: 1px solid var(--kf-hair);
        box-shadow: 0 12px 40px rgba(0,0,0,.15);
    }

    /* ---------- 滑杆：颜色由 .streamlit/config.toml 的 primaryColor 统一控制，
       旧的 data-baseweb="slider" 选择器在 1.60 已失效，无需再写 ---------- */

    /* ---------- 提示条 / 展开器 / 代码块 ---------- */
    div[data-testid="stAlert"], .stAlert {
        border-radius: 14px !important; border: 1px solid var(--kf-hair-soft) !important;
        box-shadow: var(--kf-shadow-s);
    }
    /* 1.60: stExpander 的 testid 从 <details> 挪到外层 <div>，选择器不限定标签 */
    [data-testid="stExpander"] {
        border-radius: 14px !important; border: 1px solid var(--kf-hair) !important;
        background: var(--kf-surface) !important; box-shadow: var(--kf-shadow-s);
    }
    /* 展开器里的删除小圆按钮（词库×）：缩到 30px */
    [data-testid="stExpander"] .stButton button[data-testid="stBaseButton-primary"] {
        width: 30px !important; height: 30px !important; font-size: 13px;
    }
    pre {
        border-radius: 12px !important; border: 1px solid var(--kf-hair) !important;
        background: var(--kf-bg) !important;
    }

    /* 裸 hr 也输了给 emotion 类，同样要 !important。
       .kol-divider 跟着加 !important：两条都带 !important 时按特异性决胜，
       .kol-divider(0,1,0) > hr(0,0,1)，所以卡片内的分隔线仍是更浅的 hair-soft。 */
    hr { border-color: var(--kf-hair) !important; border-width: 1px !important; }

    /* ---------- 数据表格：发丝线分隔，去掉粗框 ---------- */
    [data-testid="stDataFrame"] { border-radius: 13px; overflow: hidden; border: 1px solid var(--kf-hair); }

    /* ---------- 关掉系统级的减少动态效果时，过渡也一起关 ---------- */
    @media (prefers-reduced-motion: reduce) {
        .channel-card, .stButton button, .stDownloadButton button,
        [data-testid="stVerticalBlock"]:has(> .element-container .kol-card-marker),
        [data-testid="stVerticalBlock"]:has(> .element-container .kol-row-marker),
        .stTabs [role="tab"] {
            transition: none !important;
        }
        .channel-card:hover { transform: none; }
    }
</style>
""", unsafe_allow_html=True)

# ============================================================
# 预置关键词库
# ============================================================

KEYWORD_LIBRARY = {
    "家居收纳": [
        "자취방 꾸미기 가성비", "원룸 수납 정리", "자취생 필수템 추천",
        "다이소 수납템", "집꾸미기 브이로그", "작은 방 인테리어",
        "혼자 사는 여자 방 꾸미기", "정리정돈 꿀팁", "미니멀 라이프 자취",
    ],
    "平价美妆": [
        "가성비 화장품 추천", "학생 메이크업 화장품", "올리브영 추천템",
        "데일리 메이크업 학생", "출근 메이크업 추천", "로드샵 화장품 추천",
        "만원 이하 화장품", "화장품 언박싱 추천",
    ],
    "宿舍好物": [
        "대학생 필수템 추천", "기숙사 필수템", "개강 준비물 리스트",
        "기숙사 꾸미기 템", "대학생 브이로그 자취", "자취생 꿀템 추천",
        "대학생 개강 준비",
    ],
    "通勤配件": [
        "직장인 가방 추천 여자", "출근 가방 미니백", "왓츠인마이백 직장인",
        "가벼운 미니백 추천", "가성비 데일리백", "직장인 출근룩 가방",
        "통근룩 코디 추천",
    ],
    "宠物用品": [
        "고양이 필수템 추천", "강아지 용품 추천", "펫용품 가성비",
        "펫테리어", "집사 브이로그", "고양이 용품 언박싱",
        "반려동물 용품 추천",
    ],
    "学生用品": [
        "문구 추천 학생", "공부 브이로그 문구템", "다이소 문구 추천",
        "필통 꾸미기", "아이패드 공부템", "스터디 위드 미 공부",
        "문구 언박싱 추천",
    ],
}


def _safe(text) -> str:
    """
    清理动态文本，防止破坏卡片排版。
    视频标题里常带 | 竖线、< > 符号、换行等，直接塞进HTML会让排版引擎
    误判，导致卡片变成一堆代码。这里统一转义/替换掉这些"捣乱"字符。
    """
    if text is None:
        return ""
    text = str(text)
    text = html_lib.escape(text)          # 转义 < > & " '
    text = text.replace("|", "｜")        # 竖线换成全角，避免被当成表格
    text = text.replace("\n", " ")        # 换行换成空格
    return text


def _render_html(html_str: str):
    """
    安全渲染自定义HTML，防止被Markdown误判成代码块（卡片变一堆代码）。
    两个坑：
    ① 纯空白行会被Markdown当成"空行"——HTML块遇到空行就终止，其后内容
       全部变成原始代码显示。当频道没有商业化历史时 comm_html 为空，它所在
       的行就成了纯空白行，正是"卡片变代码"反复复发的根因。
    ② 层级缩进（行首多个空格）可能被Markdown当成缩进代码块。
    统一处理：删掉纯空白行 + 去掉每行行首缩进（空白对HTML渲染无意义）。
    """
    lines = [line.strip() for line in html_str.split("\n") if line.strip()]
    st.markdown("\n".join(lines), unsafe_allow_html=True)


def _status_date_html(status: str, email_sent_date, introduced_date, status_date=None) -> str:
    """根据状态返回小字日期 HTML（用于已发邮件 / 已引入 / 已淘汰下方）。"""
    date_str = ""
    if status == "已发邮件" and email_sent_date:
        date_str = f"📧 {str(email_sent_date)[:10]}"
    elif status == "已引入" and introduced_date:
        date_str = f"🤝 {str(introduced_date)[:10]}"
    elif status == "已淘汰" and status_date:
        date_str = f"🗑 淘汰于 {str(status_date)[:10]}"
    if date_str:
        return f'<div class="status-date">{date_str}</div>'
    return ""


def _apply_status_date(record: dict, new_status: str):
    """本地模式下，根据新状态补录发邮件/引入时间。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    record["status"] = new_status
    record["status_date"] = now
    if new_status == "已发邮件":
        record["email_sent_date"] = now
    # 和线上 update_status 同一条规则：离开「已引入」就把引入日期清掉
    record["introduced_date"] = now if new_status == "已引入" else None


def _flash(msg: str, kind: str = "success", where: str = "lib"):
    """操作结果的提示：先存 session_state，等 st.rerun() 之后重新渲染。
    （toast/.success 紧跟 st.rerun 会被这次重跑吃掉，用户只看到卡片凭空消失，以为没生效）
    where 决定在哪儿渲染：lib=网红库，side=左侧栏，避免两边互相把对方的提示抢走。"""
    box = st.session_state.setdefault(f"_flash_{where}", [])
    box.append((kind, msg, time.time()))
    del box[:-5]                       # 只留最后 5 条，防止越积越多


def _render_flash(where: str = "lib", max_age: float = 120.0):
    """把攒下的提示渲染出来；超过 max_age 秒的旧消息直接丢掉（免得莫名其妙的复盘）"""
    now = time.time()
    for kind, msg, ts in (st.session_state.pop(f"_flash_{where}", []) or []):
        if now - ts > max_age:
            continue
        fn = {"success": st.success, "error": st.error,
              "warning": st.warning}.get(kind, st.info)
        st.toast(msg)
        fn(msg)


def _lib_row_hint(db, channel_id: str, was_in_lib: bool) -> str:
    """补一句「去哪儿看」：已在库的老记录只改状态，added_date 不变，
    在默认「添加时间」倒序的库列表里根本不在第一页。"""
    if not was_in_lib:
        return ""
    rec = db.get_record(channel_id) if db else None
    added = str((rec or {}).get("added_date") or "")[:10]
    head = f"（{added} 已入库，本次没有新增行" if added else "（本次只改状态，没有新增行"
    return head + "；库页把排序切到「状态变更时间」，它就是第 1 条）"


def _append_reason(old_notes: str, new_status: str, reason: str) -> str:
    """把拒绝/淘汰原因拼进备注（带日期标记，方便以后翻查）。"""
    tag = "拒绝原因" if new_status == "已拒绝" else "淘汰原因"
    stamp = datetime.now().strftime("%m-%d")
    entry = f"[{stamp}{tag}] {reason.strip()}"
    old_notes = (old_notes or "").strip()
    return f"{old_notes}\n{entry}" if old_notes else entry


def _owner_warn(msg: str):
    """攒一条「归属没写上」的告警，等 rerun 之后渲染（这里写的是 session，不直接弹）"""
    st.session_state.setdefault("_owner_warn", []).append(msg)
    del st.session_state["_owner_warn"][:-5]


def _render_owner_warn():
    for m in (st.session_state.pop("_owner_warn", []) or [])[:3]:
        st.warning(f"⚠️ {m}")


def _stamp_owner(db, channel_id: str, who: str, name: str = "") -> bool:
    """发邮件即把归属覆盖成当前登录人，并把失败说出来。
    状态改成功了但归属没写上（人可能已被队友删掉）时，用户会以为 TA 已归到自己名下，
    属于最典型的静默失效，所以这里必须留痕。"""
    try:
        ok = bool(db.stamp_recruiter(channel_id, who))
    except Exception:
        ok = False
    if not ok:
        _owner_warn(f"「{name or channel_id}」的状态改了，但归属没改成「{who}」"
                    "（这条记录可能已被队友删除），到网红库确认一下")
    return ok


def _apply_status_change(rec: dict, new_status: str, reason: str = "") -> bool:
    """应用单条状态变更（自动判断 DB/本地模式）；填了原因就追加到备注。
    返回是否真的写入成功（记录已被删除时命中 0 行 → False）"""
    cid = rec.get("channel_id", "")
    _db = get_db()
    ok = True
    if _db:
        ok = _db.update_status(cid, new_status)
        if ok and reason.strip():
            # 底稿现读库里最新备注（缓存行可能已过期），避免覆盖别人的并发编辑
            latest = _db.get_record(cid)
            old_notes = (latest.get("notes") or "") if latest else (rec.get("notes", "") or "")
            _db.update_notes(cid, _append_reason(old_notes, new_status, reason))
        # Phase 2：改成「已发邮件」= 本人这次对外触达，归属当场覆盖成当前登录人
        if ok and new_status == "已发邮件":
            _who = (st.session_state.get("user_name") or "").strip()
            if _who:
                _stamp_owner(_db, cid, _who, rec.get("channel_name", ""))
    else:
        ok = False
        for lr in st.session_state.local_db:
            if lr.get("channel_id") == cid:
                _apply_status_date(lr, new_status)
                if reason.strip():
                    lr["notes"] = _append_reason(lr.get("notes", "") or "", new_status, reason)
                if new_status == "已发邮件" and (st.session_state.get("user_name") or "").strip():
                    lr["discovered_by"] = st.session_state["user_name"]
                ok = True
                break
    _invalidate_lib_caches()
    return ok


def _enrich_with_ai(results: list, status_box=None) -> str:
    """第二期核心：挖掘完成后把结果批量交给 AI——定垂类、打相关度、出标签，
    然后用四维权重重算评分并重新排序。返回 AI 说明文字供界面显示。
    AI 未配置/失败时内部会给中性值，不影响主流程。"""
    if not results:
        return ""

    def _say(m):
        if status_box is not None:
            try:
                status_box.info(f"🔍 {m}")
            except Exception:
                pass

    _ok, _fail, note = analyze_channels(results, status_cb=_say)
    for r in results:
        if r.get("ai_category"):
            r["category"] = r["ai_category"]
        r["scores"] = score_channel(r, st.session_state.config)
    results.sort(key=lambda x: x["scores"]["total"], reverse=True)
    return note


def _refresh_naver_channel(channel_id: str, channel_name: str, owner: str = "") -> tuple[bool, str]:
    """刷新 Naver 网红（NV 开头）：重新查博客邻居数。邻居数只是门槛，不进评分。"""
    user_name = st.session_state.get("user_name", "")
    if owner and owner != user_name:
        return False, f"只能刷新自己挖掘的网红（{channel_name} 由 {owner} 负责）"
    _db = get_naver_db()
    rec = None
    if _db:
        rec = _db.get_record(channel_id)
    else:
        for lr in st.session_state.local_db_naver:
            if lr.get("channel_id") == channel_id:
                rec = lr
                break
    if not rec:
        return False, f"⚠️ {channel_name}：库里找不到这条记录"
    with st.spinner(f"刷新 {channel_name} 中..."):
        stats = refresh_naver_record(rec, proxy=st.session_state.get("naver_proxy", ""))
    if not stats:
        return False, f"⚠️ {channel_name}：博客主页暂时打不开，没刷新到（不影响库里数据）"
    new_data = {
        "subscribers": stats["neighbors"],
        "avg_views_30d": rec.get("avg_views_30d", 0),
        "view_sub_ratio": rec.get("view_sub_ratio", 0),
        "last_upload": rec.get("last_upload", ""),
        "scores": {"total": rec.get("score_total", 0)},
    }
    if _db:
        _db.update_last_checked(channel_id, True, new_data)
    else:
        rec["subscribers"] = stats["neighbors"]
        rec["last_checked"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 只就地补 Naver 缓存：整库失效会把 YouTube 库那 1000+ 行的缓存也清掉，
    # 刷新一个人却害得下一次打开网红库重新全表拉一遍
    _nv_cache_patch(channel_id, subscribers=stats["neighbors"],
                    last_checked=datetime.now().strftime("%Y-%m-%d %H:%M"))
    return True, f"✅ {channel_name}：邻居数已更新为 {stats['neighbors']:,}"


def _refresh_one_channel(channel_id: str, channel_name: str, category: str, owner: str = "") -> tuple[bool, str]:
    """刷新单个网红的基础数据（订阅/均播/评分/最近更新）。

    返回 (成功?, 提示消息)。成功时会更新数据库并清空相关缓存。
    只有该网红的挖掘人（discovered_by）与当前登录用户一致时才允许刷新。
    """
    if str(channel_id).startswith("NV"):
        return _refresh_naver_channel(channel_id, channel_name, owner)
    user_name = st.session_state.get("user_name", "")
    if owner and owner != user_name:
        return False, f"只能刷新自己挖掘的网红（{channel_name} 由 {owner} 负责）"

    if not st.session_state.get("api_key"):
        return False, "需要 API Key，请先在左侧填入后再刷新"

    with st.spinner(f"刷新 {channel_name} 中..."):
        chs = get_channels([channel_id], st.session_state.api_key, st.session_state.quota)
        if not chs:
            return False, f"⚠️ {channel_name}：无法获取频道信息"

        ch_info = list(chs.values())[0]
        result = verify_channel(ch_info, st.session_state.api_key, st.session_state.quota, st.session_state.config)
        _db = get_db()

        if result:
            # 第二期：刷新时也跑一次 AI（单个频道，几秒钟），保证垂类/相关度是最新的
            if ai_ready():
                analyze_channels([result])
                if result.get("ai_category"):
                    result["category"] = result["ai_category"]
            result["scores"] = score_channel(result, st.session_state.config)
            if _db:
                _db.update_last_checked(channel_id, True, result)
            else:
                # 本地模式：直接更新内存里的测试数据
                for lr in st.session_state.local_db:
                    if lr.get("channel_id") == channel_id:
                        lr["subscribers"] = result.get("subscribers", lr.get("subscribers", 0))
                        lr["avg_views_30d"] = result.get("avg_views_30d", lr.get("avg_views_30d", 0))
                        lr["avg_views_short"] = result.get("avg_views_short", 0)
                        lr["avg_views_long"] = result.get("avg_views_long", 0)
                        lr["shorts_count"] = result.get("shorts_count", 0)
                        lr["view_sub_ratio"] = result.get("view_sub_ratio", lr.get("view_sub_ratio", 0))
                        lr["last_upload"] = result.get("last_upload", lr.get("last_upload", ""))
                        lr["score_total"] = result["scores"].get("total", lr.get("score_total", 0))
                        lr["last_checked"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                        break
            _invalidate_lib_caches()
            return True, f"✅ {channel_name}：数据已刷新"
        else:
            if _db:
                _db.update_last_checked(channel_id, False)
            _invalidate_lib_caches()
            return True, f"⚠️ {channel_name}：已标记为不活跃"


# ============================================================
# 批量操作辅助函数
# ============================================================

def _init_batch_state():
    """确保 batch_selected 集合存在"""
    if "batch_selected" not in st.session_state:
        st.session_state.batch_selected = set()


def _on_batch_check(cid: str):
    """单个勾选框变化时的回调（Streamlit on_change）"""
    _init_batch_state()
    if st.session_state.get(f"bchk_{cid}", False):
        st.session_state.batch_selected.add(cid)
    else:
        st.session_state.batch_selected.discard(cid)


def _on_row_status_change(cid: str, rec: dict, widget_key: str):
    """状态下拉的 on_change 回调：只有用户真的拨动下拉才触发。
    旧写法在每次渲染时比较「下拉值≠库状态」就改库，批量改状态后
    下拉残留的旧值会被误判成用户操作、把刚改的状态改回去。"""
    val = st.session_state.get(widget_key)
    if not val or val == rec.get("status", "新发现"):
        return
    ok = _apply_status_change(rec, val)
    _invalidate_lib_caches()
    _name = rec.get('channel_name', '')
    if ok:
        st.session_state["_status_change_msg"] = f"✅ 「{_name}」已改为 {val}"
    else:
        st.session_state["_status_change_msg"] = (
            f"⚠️ 「{_name}」没改成：TA 可能已被队友删除，刷新后看不到就是已删除")


def _clear_batch_selection():
    """清空所有批量勾选状态"""
    cids = list(st.session_state.get("batch_selected", set()))
    st.session_state.batch_selected = set()
    for cid in cids:
        key = f"bchk_{cid}"
        if key in st.session_state:
            st.session_state[key] = False


# ============================================================
# Session State 初始化
# ============================================================

if "api_key" not in st.session_state:
    st.session_state.api_key = ""
if "naver_id" not in st.session_state:
    st.session_state.naver_id = ""
if "naver_secret" not in st.session_state:
    st.session_state.naver_secret = ""
if "naver_proxy" not in st.session_state:
    st.session_state.naver_proxy = ""
if "supabase_url" not in st.session_state:
    st.session_state.supabase_url = SUPABASE_URL
if "supabase_key" not in st.session_state:
    st.session_state.supabase_key = SUPABASE_KEY
if "db" not in st.session_state:
    st.session_state.db = None  # InfluencerDB 实例
if "naver_db" not in st.session_state:
    st.session_state.naver_db = None  # NaverInfluencerDB 实例（独立表 naver_influencers）
if "local_db_naver" not in st.session_state:
    st.session_state.local_db_naver = []  # 本地模式下的 Naver 网红测试数据
if "quota" not in st.session_state:
    st.session_state.quota = QuotaTracker()
if "search_results" not in st.session_state:
    st.session_state.search_results = []
if "search_log" not in st.session_state:
    st.session_state.search_log = []


# ============================================================
# 「搜索被打断」自检
# ------------------------------------------------------------
# Streamlit 的规则：你一有任何新动作（点按钮、敲字），它就把正在跑的这轮脚本
# 掐断、从头重跑。搜索是在同一轮里跑完的，掐断时"最后才写结果"那行根本来不及执行
# —— 这就是以前"刷一下人全没了"的根因。现在改成边跑边记账，这里负责识别：
# 上一轮立的 _search_running 牌子如果还立着，说明上一轮就是被打断的。
# ============================================================
def _is_streamlit_control(exc) -> bool:
    """区分真错误和 Streamlit 自己的"打断重跑"信号：后者必须原样抛出，
    否则会被 try/except 吞掉，页面重跑机制就坏了。"""
    for _k in type(exc).__mro__:
        if "ScriptControl" in _k.__name__ or _k.__name__ in (
                "RerunException", "StopException", "StopExceptionScriptControl"):
            return True
    return False


if st.session_state.get("_search_running"):
    st.session_state._search_interrupted = True
st.session_state.pop("_search_running", None)
if "config" not in st.session_state:
    st.session_state.config = DEFAULT_CONFIG.copy()
if "user_name" not in st.session_state:
    st.session_state.user_name = ""
# 本地模式备用数据
if "local_db" not in st.session_state:
    st.session_state.local_db = [
        {
            "channel_id": "test_email_001",
            "channel_name": "测试频道-已发邮件",
            "channel_url": "https://www.youtube.com/@testemail",
            "category": "平价美妆",
            "subscribers": 12000,
            "score_total": 82,
            "status": "已发邮件",
            "discovered_by": "测试员",
            "emails": "test@example.com",
            "notes": "本地测试数据",
            "added_date": "2026-08-01 10:00",
            "status_date": "2026-08-05 14:30",
            "last_upload": "2026-08-04",
            "last_checked": "2026-08-05 14:30",
            "email_sent_date": "2026-08-05",
            "introduced_date": None,
        },
        {
            "channel_id": "test_onboard_002",
            "channel_name": "测试频道-已发邮件2",
            "channel_url": "https://www.youtube.com/@testonboard",
            "category": "家居收纳",
            "subscribers": 8500,
            "score_total": 78,
            "status": "已发邮件",
            "discovered_by": "测试员",
            "emails": "onboard@example.com",
            "notes": "本地测试数据",
            "added_date": "2026-08-02 09:00",
            "status_date": "2026-08-06 11:00",
            "last_upload": "2026-08-03",
            "last_checked": "2026-08-06 11:00",
            "email_sent_date": "2026-08-05",
            "introduced_date": "2026-08-06",
        },
    ]


# ============================================================
# Supabase 登录门禁（数据库已上锁：匿名读不到数据，读写都要带登录凭证）
# ============================================================

def _sb_token_post(path, payload):
    return requests.post(f"{SUPABASE_URL}{path}", json=payload, timeout=20,
                         headers={"apikey": SUPABASE_KEY,
                                  "Content-Type": "application/json"})


def _sb_store_session(d, fallback_mail):
    st.session_state.sb_token = d["access_token"]
    st.session_state.sb_refresh = d.get("refresh_token") or ""
    # access token 约 1 小时过期，提前 2 分钟视为失效 → 自动续期
    st.session_state.sb_expiry = time.time() + int(d.get("expires_in") or 3600) - 120
    st.session_state.sb_email = ((d.get("user") or {}).get("email")) or fallback_mail


def _sb_clear_session():
    for _k in ("sb_token", "sb_refresh", "sb_expiry"):
        st.session_state.pop(_k, None)


def _sb_try_refresh():
    if not st.session_state.get("sb_refresh"):
        return False
    try:
        r = _sb_token_post("/auth/v1/token?grant_type=refresh_token",
                           {"refresh_token": st.session_state.sb_refresh})
        if r.status_code != 200:
            return False
        _sb_store_session(r.json(), st.session_state.get("sb_email", ""))
        return True
    except Exception:
        return False


def sb_login_gate():
    """未登录：渲染登录框并停住整页；已登录：保证 token 新鲜并同步给 yts_sync。"""
    if st.session_state.get("sb_token") and time.time() > st.session_state.get("sb_expiry", 0):
        if not _sb_try_refresh():
            _sb_clear_session()
    if st.session_state.get("sb_token"):
        try:
            import yts_sync as _yts_sync
            _yts_sync.set_token(st.session_state.sb_token)
        except Exception:
            pass
        return
    st.markdown("### 🔐 团队登录")
    st.caption("网红库已开启权限保护：用团队账号（和网页版同一个邮箱密码）登录后才能查看和修改数据。")
    with st.form("sb_login_form"):
        _mail = st.text_input("账号邮箱", value=st.session_state.get("sb_email", ""))
        _pw = st.text_input("密码", type="password")
        _ok = st.form_submit_button("登录", type="primary")
    if _ok:
        if not _mail.strip() or not _pw:
            st.error("邮箱和密码都要填")
        else:
            try:
                r = _sb_token_post("/auth/v1/token?grant_type=password",
                                   {"email": _mail.strip(), "password": _pw})
                d = r.json() if r.text else {}
                if r.status_code == 200 and d.get("access_token"):
                    _sb_store_session(d, _mail.strip())
                    st.rerun()
                else:
                    st.error("登录失败：" + (d.get("error_description") or d.get("msg")
                                            or f"账号或密码不对（HTTP {r.status_code}）"))
            except Exception as e:
                st.error(f"网络错误：{e}")
    st.stop()


sb_login_gate()


# ============================================================
# 数据库连接
# ============================================================

def get_db():
    """获取数据库实例（Supabase 或本地模式）"""
    # Key 还是占位符（没配置）时不连接，走本地模式
    if st.session_state.supabase_key == "PASTE_YOUR_ANON_KEY_HERE":
        return None
    if st.session_state.supabase_url and st.session_state.supabase_key:
        try:
            from database import InfluencerDB
            if st.session_state.db is None:
                st.session_state.db = InfluencerDB(
                    st.session_state.supabase_url, st.session_state.supabase_key
                )
            st.session_state.db.client.postgrest.auth(st.session_state.sb_token)
            return st.session_state.db
        except Exception:
            return None
    return None


def get_naver_db():
    """获取 Naver 网红独立表实例（naver_influencers，与 YouTube 的 influencers 分开）"""
    if st.session_state.supabase_key == "PASTE_YOUR_ANON_KEY_HERE":
        return None
    if st.session_state.supabase_url and st.session_state.supabase_key:
        try:
            from database import NaverInfluencerDB
            if st.session_state.naver_db is None:
                st.session_state.naver_db = NaverInfluencerDB(
                    st.session_state.supabase_url, st.session_state.supabase_key
                )
            st.session_state.naver_db.client.postgrest.auth(st.session_state.sb_token)
            return st.session_state.naver_db
        except Exception:
            return None
    return None


# Naver 独立表建表语句（在 Supabase SQL Editor 里粘贴运行一次即可）
NAVER_TABLE_SQL = """CREATE TABLE naver_influencers (
  id BIGSERIAL PRIMARY KEY,
  channel_id TEXT UNIQUE NOT NULL,
  channel_name TEXT DEFAULT '',
  channel_url TEXT DEFAULT '',
  about_url TEXT DEFAULT '',
  category TEXT DEFAULT '',
  content_category TEXT DEFAULT '',
  subscribers INTEGER DEFAULT 0,
  avg_views_30d INTEGER DEFAULT 0,
  view_sub_ratio REAL DEFAULT 0,
  last_upload TEXT DEFAULT '',
  score_total INTEGER DEFAULT 0,
  score_detail TEXT DEFAULT '',
  emails TEXT DEFAULT '',
  has_commercial BOOLEAN DEFAULT FALSE,
  commercial_evidence TEXT DEFAULT '',
  recent_titles TEXT DEFAULT '',
  thumbnails TEXT DEFAULT '',
  status TEXT DEFAULT '新发现',
  status_date TEXT DEFAULT '',
  discovered_by TEXT DEFAULT '',
  email_sent_date TEXT,
  introduced_date TEXT,
  notes TEXT DEFAULT '',
  added_date TEXT DEFAULT '',
  last_checked TEXT DEFAULT ''
);

ALTER TABLE naver_influencers ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Allow all access" ON naver_influencers
  FOR ALL USING (true) WITH CHECK (true);"""


def _nv_table_ready_cached() -> tuple[bool, bool]:
    """探测 naver_influencers 表是否建好（带缓存，避免每次交互都查 Supabase——
    公司网络下单次查询要 1-4 秒，不缓存会把整站拖卡）。
    返回 (表可用?, 本次是否真的发了探测请求)。建好后永久记住；没建好时每 60 秒最多探一次。"""
    ss = st.session_state
    if ss.get("_nv_tbl_ready") is True:
        return True, False
    if time.time() - ss.get("_nv_tbl_probe_ts", 0) < 60:
        return False, False
    db = get_naver_db()
    if not db:
        return False, False  # 本地模式无表概念
    ss["_nv_tbl_probe_ts"] = time.time()
    ready, _err = db.table_ready()
    ss["_nv_tbl_ready"] = ready
    return ready, True


def _get_nv_lib_records(force: bool = False) -> tuple[list, bool]:
    """Naver 库记录 + 本次是否读取失败。
    失败结果一律不进缓存：一次网络抖动就把空列表挂上去，整个 Naver 库看起来像被清空了。
    增删改由 _nv_cache_patch/_nv_cache_drop 就地同步，_invalidate_lib_caches 兜底清掉。"""
    db = get_naver_db()
    if not db:
        return list(st.session_state.local_db_naver), False
    cached = st.session_state.get("_nv_lib_cache")
    if not force and isinstance(cached, list):
        return cached, False
    try:
        recs = db.get_all()
    except Exception:
        return (cached if isinstance(cached, list) else []), True
    failed = bool(getattr(db, "last_query_failed", False))
    if failed:
        return (cached if isinstance(cached, list) else []), True
    st.session_state["_nv_lib_cache"] = recs
    return recs, False


def _nv_cache_patch(channel_id: str, **fields) -> None:
    """改完 Naver 表后把已缓存的列表就地同步。
    不清整个缓存：清一次 = 下次渲染重新全表拉一遍（公司网络 1-4 秒），
    备注是每敲一下就存的，靠清缓存会把页面拖卡；也不至于让页面停在旧值上。"""
    cache = st.session_state.get("_nv_lib_cache")
    if not isinstance(cache, list):
        return
    for r in cache:
        if isinstance(r, dict) and r.get("channel_id") == channel_id:
            r.update(fields)
            return


def _nv_cache_drop(channel_id: str) -> None:
    cache = st.session_state.get("_nv_lib_cache")
    if isinstance(cache, list):
        st.session_state["_nv_lib_cache"] = [
            r for r in cache
            if not (isinstance(r, dict) and r.get("channel_id") == channel_id)]


def _nv_table_guidance(tag: str = "top"):
    """Naver 独立表还没建时的引导提示"""
    st.warning("⚠️ Naver 网红的数据表还没建（只需建一次，和 YouTube 库完全分开）")
    with st.expander("📖 点我看建表步骤（2 分钟）"):
        st.markdown("""
**1.** 打开 Supabase（supabase.com）→ 进入 kol-finder 项目

**2.** 左侧找到 **SQL Editor**（和当初建 influencers 表同一个地方）

**3.** 把下面这段完整复制粘贴进去，点 **Run**
""")
        st.code(NAVER_TABLE_SQL, language="sql")
        st.markdown("看到绿色 **Success** 就好了。")
    # key 必须带 tag：这个提示会在同一轮里出现两次（Naver 挖掘页 + Naver 库页），
    # 用固定 key 会直接抛 StreamlitDuplicateElementKey 整页报错
    if st.button("✅ 我建好表了，点这里刷新", key=f"nv_tbl_recheck_{tag}"):
        st.session_state.pop("_nv_tbl_ready", None)
        st.session_state.pop("_nv_tbl_probe_ts", None)
        st.session_state.pop("_nv_lib_cache", None)
        st.rerun()


@st.cache_data(ttl=180, show_spinner=False)
def _get_all_records_cached(db_url, db_key, sb_token):
    """带缓存的全表读取：原来导出/批量操作每次点都全表 select("*") 拉一遍。
    返回 (记录, 本次是否读取失败)。失败结果必须由调用方事后 clear ——
    在函数体里 clear 是无效的，Streamlit 是等函数返回后才把结果写进缓存。"""
    from database import InfluencerDB
    db = InfluencerDB(db_url, db_key)
    if sb_token:
        db.client.postgrest.auth(sb_token)
    rows = db.get_all()
    return rows, getattr(db, "last_query_failed", False)


def get_all_records_safe() -> tuple:
    """(记录, 是否读取失败)。本地模式读 session，不存在失败一说。"""
    db = get_db()
    if not db:
        return st.session_state.local_db, False
    rows, failed = _get_all_records_cached(st.session_state.supabase_url,
                                           st.session_state.supabase_key,
                                           st.session_state.sb_token)
    if failed:
        _get_all_records_cached.clear()   # 一次网络抖动不能把空表挂满 3 分钟
    return rows, failed


def get_all_records() -> list[dict]:
    """获取所有网红记录（Supabase 缓存 3 分钟，本地模式实时）"""
    return get_all_records_safe()[0]


@st.cache_data(ttl=180, show_spinner=False)
def _count_records(db_url, db_key, sb_token, status, category_tuple, content_category_tuple,
                   discoverer, discoverer_name, name_q):
    """带缓存的筛选计数（内部临时创建 DB 连接，避免 session_state 不可哈希问题）。
    返回 (数量, 本次查询是否失败)。失败结果由调用方负责 clear。"""
    from database import InfluencerDB
    db = InfluencerDB(db_url, db_key)
    if sb_token:
        db.client.postgrest.auth(sb_token)
    n = db.count_records(
        status=status,
        category=list(category_tuple) if category_tuple else None,
        content_category=list(content_category_tuple) if content_category_tuple else None,
        discoverer=discoverer,
        discoverer_name=discoverer_name,
        name_query=name_q,
    )
    return n, getattr(db, "last_query_failed", False)


@st.cache_data(ttl=180, show_spinner=False)
def _get_paginated_records(db_url, db_key, sb_token, page, page_size, status, category_tuple,
                           content_category_tuple,
                           discoverer, discoverer_name, sort_by, descending, name_q):
    """带缓存的分页查询（内部临时创建 DB 连接）。返回 (记录, 是否失败)；
    失败结果由调用方负责 clear，否则一次抖动会让列表连续几分钟显示成空库"""
    from database import InfluencerDB
    db = InfluencerDB(db_url, db_key)
    if sb_token:
        db.client.postgrest.auth(sb_token)
    rows = db.get_records_paginated(
        page=page,
        page_size=page_size,
        status=status,
        category=list(category_tuple) if category_tuple else None,
        content_category=list(content_category_tuple) if content_category_tuple else None,
        discoverer=discoverer,
        discoverer_name=discoverer_name,
        sort_by=sort_by,
        descending=descending,
        name_query=name_q,
    )
    return rows, getattr(db, "last_query_failed", False)


@st.cache_data(ttl=300, show_spinner=False)
def get_full_keyword_library() -> dict:
    """
    获取完整关键词库（全队共享版）。
    优先用公共库里的（大家可以随时增删）；
    公共库表还是空的（第一次用）→ 自动把内置默认词库写进去；
    连不上公共库 → 退回内置默认词库，保证随时有词可用。
    """
    db = get_db()
    if db:
        db_kws = db.get_keywords()
        if db_kws:
            return db_kws
        # 表是空的（第一次使用），用内置默认词库初始化一次
        db.seed_keywords(KEYWORD_LIBRARY)
        return KEYWORD_LIBRARY
    return KEYWORD_LIBRARY


@st.cache_data(ttl=60, show_spinner=False)
def _get_dedup_records(db_url, db_key, sb_token):
    """带缓存的去重轻量记录查询（搜索页用，避免全表拉取）。
    返回 (记录, 是否失败)：失败会返回空表，若不告诉调用方，搜索页会把
    已在库的频道全当成新频道（去重标记全错），且这个错要挂满 60 秒。"""
    from database import InfluencerDB
    db = InfluencerDB(db_url, db_key)
    if sb_token:
        db.client.postgrest.auth(sb_token)
    return db.get_dedup_records(), getattr(db, "last_query_failed", False)


@st.cache_data(ttl=180, show_spinner=False)
def _count_all_statuses(db_url, db_key, sb_token):
    """带缓存的全状态计数：一次请求拿到 总数+各状态数量（原来要发3次请求）。
    返回 (统计dict, 是否失败)；失败结果由调用方负责 clear。"""
    from database import InfluencerDB
    db = InfluencerDB(db_url, db_key)
    if sb_token:
        db.client.postgrest.auth(sb_token)
    if hasattr(db, "count_by_status"):
        out = db.count_by_status()
    else:
        # 兜底：database.py 还是旧版（没有 count_by_status）时，逐状态计数，不崩页面
        out = {"total": db.count_records()}
        for _s in ["新发现", "已发邮件", "已引入"]:
            out[_s] = db.count_records(status=_s)
    return out, getattr(db, "last_query_failed", False)


def _invalidate_lib_caches():
    """网红库数据有变动时统一调用：清掉列表/计数缓存，并丢弃已生成的导出内容
    （避免导出面板里留着改动前的旧数据）"""
    _count_records.clear()
    _count_all_statuses.clear()
    _get_paginated_records.clear()
    _get_dedup_records.clear()
    _get_all_records_cached.clear()
    st.session_state.pop("_export_rows", None)
    st.session_state.pop("_nv_lib_cache", None)


def _manual_invite_fetch(raw: str) -> tuple[str, dict, str]:
    """「贴链接邀约」单条处理：认链接 → 补全数据 → 入库/刷新 → 返回可直接出邮件的记录。

    返回 (kind, 记录, 提示语)：kind 为 "new"（本次新入库）/"old"（库里已有）/"nolib"（认出来了但没进库）/"bad"（没认出来）。
    新人状态直接标「已发邮件」并记发邮件日期；库里已有的只刷数据，绝不动它的状态，
    免得把「已引入 / 已合作」这种推进中的状态覆盖回退。
    """
    from database import enrich_import_channels

    raw = (raw or "").strip()
    if not raw:
        return "bad", None, "链接是空的"
    api_key, quota = st.session_state.api_key, st.session_state.quota
    reasons = {}
    ids, bad_lines, _raw_map = resolve_channel_ids([raw], api_key, quota, reasons)
    if not ids:
        why = reasons.get(raw) or reasons.get(bad_lines[0] if bad_lines else "") or "格式无法识别"
        return "bad", None, (f"没认出这个链接（{why}）：{raw}\n"
                             "支持：频道主页 / @名字 / 老式 user·c 链接 / 视频链接（自动反查频道）/ UC 开头的频道ID")

    cid = ids[0]
    with st.spinner("读取频道信息 + 最近视频 + 邮箱 + AI 垂类判定…"):
        chs = get_channels(ids, api_key, quota)
        chs = enrich_import_channels(chs, api_key, quota, st.session_state.config)
    info = chs.get(cid) or {}
    if not info.get("channel_name"):
        return "bad", None, f"YouTube 说这个频道不存在或已关闭：{raw}"
    info["channel_id"] = cid

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    _db = get_db()

    # 库里已有的标题字段是 " / " 拼接的字符串，拆开才能进邮件的「최근 올리신 「…」 영상」那句
    def _titles_of(rec):
        rt = info.get("recent_titles") or []
        if rt:
            return list(rt)
        old = rec.get("recent_titles") if rec else ""
        if isinstance(old, str) and old.strip():
            return [t.strip() for t in old.split(" / ") if t.strip()]
        return []

    if _db is None:
        hit = next((r for r in st.session_state.local_db if r.get("channel_id") == cid), None)
        if hit:
            for k, v in info.items():
                if k in ("status", "status_date", "notes", "discovered_by", "added_date", "emails"):
                    continue
                if v not in (None, "", 0):
                    hit[k] = v
            if not hit.get("emails") and info.get("emails"):
                hit["emails"] = info["emails"]
            hit["last_checked"] = now
            hit["recent_titles"] = _titles_of(hit)
            return "old", hit, f"库里已有「{hit.get('channel_name')}」，本地模式下已刷新数据，状态保持「{hit.get('status') or '未标'}」"
        info["status"] = "已发邮件"
        info["status_date"] = now
        info["email_sent_date"] = now[:10]
        info["discovered_by"] = st.session_state.user_name
        info["notes"] = "手动贴链接邀约"
        info["score_total"] = info.get("scores", {}).get("total", 0)
        st.session_state.local_db.insert(0, info)
        return "new", info, f"✅ 已入库（本地模式）：「{info.get('channel_name')}」标记为「已发邮件」"

    rec = _db.get_record(cid)
    if rec:
        refreshed = _db.update_last_checked(cid, True, info)
        _invalidate_lib_caches()
        merged = dict(rec)
        for k in ("subscribers", "avg_views_30d", "avg_views_short", "avg_views_long",
                  "view_sub_ratio", "last_upload", "score_total"):
            if info.get(k) not in (None, "", 0):
                merged[k] = info[k]
        # 邮箱优先用库里的（可能是同事手工纠正过的），库里为空才用这次新抓到的
        if not rec.get("emails") and info.get("emails"):
            merged["emails"] = info["emails"]
        if info.get("ai_category"):
            merged["category"] = info["ai_category"]
        if info.get("ai_content_category"):
            merged["content_category"] = info["ai_content_category"]
        merged["recent_titles"] = _titles_of(rec)
        return "old", merged, (f"库里已有「{rec.get('channel_name')}」，状态保持「{rec.get('status') or '未标'}」"
                               + ("，数据已刷新" if refreshed else "（数据刷新没成功，不影响出邮件）"))

    info["notes"] = "手动贴链接邀约"
    if not _db.add_influencer(info, discovered_by=st.session_state.user_name):
        info["status"] = "已发邮件"
        return "nolib", info, (f"⚠️ 入库失败：{_db.last_error or '未知原因'}。"
                               "邮件照样能生成，但这条没进网红库，稍后重试或找管理员")
    _db.update_status(cid, "已发邮件")
    _invalidate_lib_caches()
    info["status"] = "已发邮件"
    return "new", info, f"✅ 已入库：「{info.get('channel_name')}」标记为「已发邮件」，发邮件日期记为今天"


# ============================================================
# BD 邮件草稿生成（基于团队验证过的韩语话术模板，做个性化填充）
# ============================================================

# 中文垂类 → 韩语品类（用于邮件里"你的频道和XX品类很契合"这句）
CATEGORY_KO = {
    "家居收纳": "홈/인테리어",
    "平价美妆": "뷰티",
    "宿舍好物": "홈/인테리어",
    "通勤配件": "패션",
    "宠物用品": "리빙",
    "学生用品": "문구",
}


# ============================================================
# AE BD邮件模板 · 线上系统版 v1.0（2026-12-29 定稿）
# 占位符：{닉네임} {카테고리} {구체관찰} {매치논증} {월} {사례1..3}
# ============================================================

# 매치논증 문장库：按收件人垂类关键词选一句（先命中先用）
_BD_MATCH_ARGS = (
    (("살림", "수납", "청소", "정리", "자취", "생활", "리빙"),
     "국내 유통에 아직 들어오지 않은 로컬 꿀템을 {name}님이 직접 검증해 주시면, "
     "팔로워분들은 \"아직 국내에 없는 것\"을 먼저 발견하는 즐거움을 얻습니다."),
    (("패션", "코디", "데일리룩", "룩북", "옷", "스타일", "가방", "슈즈", "ootd", "아웃핏"),
     "같은 트렌드를 훨씬 낮은 가격에 구현할 수 있는 구조라, {name}님의 코디 센스가 그대로 "
     "\"이 룩 다 합쳐서 얼마?\"라는 반응으로 이어집니다."),
    (("뷰티", "네일", "화장", "메이크업", "피부", "코스메", "분꾸"),
     "성분·디자인 대비 가격이 압도적인 상품이 많아, {name}님이 직접 발라·써보며 "
     "검증해 주시는 방식과 가장 잘 맞는 카테고리입니다."),
    (("테크", "가전", "전자", "디바이스", "이어폰", "it"),
     "국내 정식 발매 전 모델과 직송 단가 구조라, {name}님의 실사용 중심 리뷰가 곧 "
     "가격 경쟁력으로 증명됩니다."),
    (("육아", "아이", "키즈", "아기", "맘카페", "장난감"),
     "소모품·장난감은 반복 구매라 단가 차이가 크게 체감되고, {name}님이 아이와 함께 "
     "검증해 주시는 점이 가장 강력한 전환 포인트입니다."),
    (("문구", "취미", "다이소", "스티커", "다이어리", "컬렉션", "피규어", "필통"),
     "국내에 없는 디자인과 대량 구성이 강점이라, {name}님의 정리·컬렉션 연출과 붙으면 "
     "\"이건 어디서 사냐\"가 자연스럽게 나옵니다."),
    (("홈카페", "카페", "주방", "요리", "쿡", "머그", "감성"),
     "감성 소품이 세트 구성으로 낮은 가격에 만나볼 수 있어, {name}님의 연출 톤이 "
     "그대로 구매로 이어집니다."),
    (("반려", "강아지", "고양이", "펫", "냥이", "멍이"),
     "액세서리·완구 종류가 압도적으로 많아, {name}님이 직접 골라 주시는 기준이 곧 "
     "팔로워의 절약이 됩니다."),
)

# 사례库（크리에이터명 (카테고리) : 링크）——收件人类目对应的案例排第一
_BD_CASES = (
    ("하봄", "네일·뷰티 소품", "https://www.youtube.com/shorts/R9RPlS1funI",
     ("뷰티", "네일", "화장", "메이크업", "피부", "코스메")),
    ("똑주부", "홈·리빙·살림", "https://www.youtube.com/shorts/XUihDNEgOuU",
     ("홈", "리빙", "살림", "수납", "정리", "인테리어", "주방", "자취", "카페")),
    ("서하", "패션·데일리룩", "https://www.youtube.com/shorts/eJPQ7ijgqDc",
     ("패션", "코디", "데일리룩", "룩", "옷", "가방", "슈즈", "스타일")),
)


def _pick_match_arg(name: str, hay: str) -> str:
    hay = (hay or "").lower()
    for kws, sentence in _BD_MATCH_ARGS:
        if any(k in hay for k in kws):
            return sentence.replace("{name}", name)
    return (f"{name}님이 콘텐츠를 정리해 주시는 방식 자체가 \"직접 보고 검증해서 소개하기\"라서, "
            f"저희 큐레이션형 협업 구조와 가장 잘 맞다고 느꼈습니다.")


def _pick_cases(hay: str) -> tuple:
    hay = (hay or "").lower()
    ranked = sorted(
        _BD_CASES,
        key=lambda c: 0 if any(k.lower() in hay for k in c[3]) else 1,
    )
    return tuple(f"{n} ({cat}) : {url}" for n, cat, url, _ in ranked[:3])


# 活动名类目词：主题与正文里的「알리 ○○ 큐레이션 스타」按博主垂类自动换词。
# 顺序＝先命中先用，所以 네일 排在 뷰티 前（美甲号不该被归成美妆）、
# 테크 排在 액세서리 前（"휴대폰 & 액세서리" 该算数码不算饰品）、
# 리빙 排在 홈 前、취미 排在 키즈／문구 前（2026-12-31 艾薇定的口径）。
_BD_CAMPAIGN_WORDS = (
    ("네일", ("네일", "속눈썹", "nail", "manicure")),
    ("뷰티", ("뷰티", "메이크업", "화장", "피부", "코스메", "분꾸", "헤어", "가발",
              "beauty", "화장품", "미용", "美妆", "彩妆")),
    ("홈카페", ("홈카페", "카페", "주방", "요리", "쿡", "머그", "커피",
                "coffee", "베이킹")),
    ("리빙", ("리빙", "일상", "브이로그", "자취", "라이프", "living", "vlog")),
    ("홈", ("홈", "인테리어", "살림", "수납", "정리", "청소",
            "가드닝", "정원", "가구", "house", "home", "garden", "家居", "收纳", "宿舍")),
    ("패션", ("패션", "코디", "데일리룩", "룩북", "옷", "스타일", "아웃핏", "ootd",
              "의류", "드레스", "가방", "신발", "슈즈", "fashion", "服饰", "穿搭")),
    ("테크", ("테크", "가전", "전자", "디바이스", "이어폰", "컴퓨터", "휴대폰",
              "it", "electronics", "appliance", "数码", "家电")),
    ("펫", ("반려", "강아지", "고양이", "냥이", "멍이", "pet", "宠物")),
    ("취미", ("취미", "수집", "장난감", "피규어", "스티커", "다이어리", "컬렉션",
              "필통", "다이소", "핸드메이드", "공예", "재봉", "hobby", "收藏", "玩具")),
    ("키즈", ("육아", "아이", "키즈", "아기", "맘카페", "완구", "유아",
              "출산", "패밀리", "kids", "baby", "母婴")),
    ("문구", ("문구", "공부", "학용품", "사무", "지식", "stationery", "文具", "学习")),
    ("스포츠", ("운동", "피트니스", "헬스", "스포츠", "요가", "러닝", "gym",
                "sport", "outdoor", "캠핑", "운동화", "运动", "健身")),
    ("액세서리", ("주얼리", "액세서리", "악세사리", "보석", "목걸이", "반지",
                  "시계", "jewelry", "accessor", "珠宝", "饰品")),
    ("푸드", ("식품", "간식", "장보기", "먹방", "음식", "푸드", "food",
              "grocery", "食品", "零食")),
)


def _campaign_word(hay: str) -> str:
    """博主垂类 → 「알리 ○○ 큐레이션 스타」里的类目短词；命中不了退回 쇼핑。"""
    hay = (hay or "").lower()
    for word, kws in _BD_CAMPAIGN_WORDS:
        if any(k.strip() in hay for k in kws):
            return word
    return "쇼핑"


# BD 邮件开头脑句里的活动月份：固定 2（2月「알리 ○○ 큐레이션 스타」이벤트，○○按博主垂类自动取）。
# 想让代码自动取"下个月"就改成 None。
CAMPAIGN_MONTH = 2


def generate_email_draft(ch: dict, user_name: str, kkt_id: str) -> tuple[str, str]:
    """
    根据网红信息生成个性化韩语 BD 邮件草稿（线上系统版 v1.0，2026-12-29 定稿）。
    返回 (主题, 正文)。占位符自动填：닉네임＝频道名、카테고리＝内容垂类（AI判定优先）、
    구체관찰＝引用真实最近视频标题（没有就用通用句，不编造）、
    매치논증＝垂类句库命中、월＝下个月、사례＝收件人类目案例排第一。
    """
    name = ch.get("channel_name", "크리에이터")
    category = ch.get("category", "")
    # 老的中文垂类走映射表；AI 判定的新垂类本身就是韩文品类名，直接用
    cat_ko = CATEGORY_KO.get(category, "") or category
    sender = user_name or "마케팅팀 담당자"
    kkt = kkt_id or "（카카오톡 ID）"

    content_cat = (ch.get("ai_content_category") or ch.get("content_category") or "").strip()
    cat_fill = content_cat or cat_ko or "커머스·라이프스타일"
    hay = f"{content_cat} {cat_ko} {category}"
    # 「알리 ○○ 큐레이션 스타」里的类目词，主题/正文/AI定制版三处共用同一个
    cw = _campaign_word(hay)

    _rt = [str(t).strip() for t in (ch.get("recent_titles") or []) if str(t).strip()]
    observe = (f"최근 올리신 「{_rt[0]}」 영상" if _rt
               else "직접 써보신 관점에서 꼼꼼히 정리해 주시는 콘텐츠")
    match_arg = _pick_match_arg(name, hay)
    next_month = CAMPAIGN_MONTH or (datetime.now().month % 12 + 1)
    case1, case2, case3 = _pick_cases(hay)

    subject = f"[알리익스프레스 협업 제안] {name}님, 알리 {cw} 큐레이션 스타로 모시고 싶습니다"

    body = f"""안녕하세요, {name}님.
알리익스프레스 마케팅팀 {sender}입니다.

평소 {cat_fill} 콘텐츠를 인상 깊게 보고 있었습니다.
특히 {observe}이 정말 인상적이었습니다.
그리고 팔로워분들과 쌓아오신 신뢰도와, 꾸준히 정리해 올리시는 채널 운영력도 큰 강점으로 느껴졌습니다.

{match_arg}

다가오는 {next_month}월 "알리 {cw} 큐레이션 스타" 이벤트를 시작으로, 연간 주요 프로모션을 함께 이끌어갈 핵심 파트너 크리에이터로 모시고 싶어 연락드립니다.

기존의 일방적인 협업과 달리, 억지스러운 광고 느낌 없이 {name}님만의 톤앤매너 그대로 직접 검증한 아이템을 소개하실 수 있는 구조입니다. 특정 제품을 지정해 드리는 방식이 아니라, 직접 큐레이션하실 수 있도록 제작지원비와 수익 구조를 함께 지원합니다.

【 ■ {name}님께 돌아가는 것 】

1) 수익 배분(R/S) 5~13% + 72시간 쿠키 정산
 링크·태그를 클릭한 팔로워가 72시간(3일) 이내에 구매하면 쿠키 트래킹으로 수수료가 자동 정산됩니다. 뷰티·패션·홈 카테고리는 평균 10% 이상. YouTube에서 크리에이터님께 직접 정산되므로, 한 번 올린 영상이 장기적인 파이프라인 수익이 됩니다.

2) 콘텐츠 제작지원비 (상품 구매비 포함 / VAT 별도)
 지원비 내에서 원하시는 상품을 자유롭게 큐레이션해 구매하시고, 남는 금액은 순수 제작비로 활용하실 수 있습니다. 세부 조건은 채널 특성에 맞춰 편하게 조율 가능합니다.

3) 품목 선정부터 CS까지 저희가 전담
 인기 상품 리스트와 트렌드 데이터를 정기 공유드리고, 상품 품질·재고 확인, 발생하는 CS와 배송 응대는 알리익스프레스가 처리합니다. 고객센터 운영 부담 없이 콘텐츠 제작에만 집중하실 수 있습니다.

4) 팔로워 전용 할인코드 및 보조금
 구독자분들께 실질적인 구매 혜택을 드릴 수 있습니다.

5) 기존 방식 그대로
 평소 활용하시던 방식으로 판매를 연결하시면 됩니다.
 (YouTube: 쇼핑 태그 + 고정댓글 / Instagram: 프로필 링크·스토리트태그·댓글 DM)

【 ■ 큐레이션 범위 】

1) 태그 등록 가능 상품 약 3,000만 개 중 직접 선택
2) 영상 1편당 태그 3개 권장 (여러 상품 동시 노출 가능)
3) 상품 리스트 요청 시 영업일 1~2일 내 엄선한 추천 리스트 전달

【 ■ 먼저 협업하신 분들 】
(평소 올리시던 콘텐츠에 태그·링크·코드만 더해 부가 수익을 만드셨습니다)

1) {case1}
2) {case2}
3) {case3}

【 ■ 회신은 편하게 】

협업 의향이 아직 명확하지 않으셔도 괜찮습니다.
평소 알리익스프레스에서 눈여겨보셨던 상품이나, 팔로워분께 소개하고 싶으셨던 아이템만 알려주셔도 됩니다.
그럼 내부 소비자 데이터로 엄선한 추천 베스트셀러 리스트를 바로 만들어 보내드리겠습니다.

카카오톡 ID : {kkt}
(메일보다 카카오가 더 빨리 답드릴 수 있습니다)

감사합니다.
알리익스프레스 마케팅팀 {sender} 드림"""

    return subject, body


# ---------- 富文本（带格式）版邮件 ----------
# 品牌色取自 Alibaba｜AliExpress 联合 logo（橙 #E8602A / 红 #D9454F / 星金 #F2C14E）
_BD_HEADING_RE = re.compile(r"^【\s*(.*?)\s*】$")
_BD_ITEM_RE = re.compile(r"^(\d\))\s*(.*)$")
_BD_URL_RE = re.compile(r"(https?://[^\s<>\"]+)")
_BD_KAKAO_RE = re.compile(r"^카카오톡\s*ID\s*[:：]\s*(.+)$")
_BD_SIGN_RE = re.compile(r"^알리익스프레스 마케팅팀 .* 드림\.?$")

_BD_RED, _BD_ORANGE, _BD_GOLD = "#D9454F", "#E8602A", "#F2C14E"
_BD_INK, _BD_DEEP, _BD_GRAY = "#1d1d1f", "#16202e", "#86868b"

_BD_P = f'style="margin:0 0 13px;font-size:15px;line-height:1.72;color:{_BD_INK}"'
_BD_H = (f'style="margin:28px 0 13px;font-size:17px;font-weight:800;letter-spacing:-.01em;'
         f'color:{_BD_DEEP};background:#fdf4f2;padding:10px 15px;'
         f'border-left:4px solid {_BD_RED};border-radius:8px"')
_BD_HEAD = (f'<p style="margin:0;font-size:23px;font-weight:800;letter-spacing:-.03em">'
            f'<span style="color:{_BD_GOLD}">★</span>'
            f'<span style="color:{_BD_RED}">AliExpress</span></p>'
            f'<p style="margin:0 0 22px;padding-bottom:14px;border-bottom:2px solid {_BD_ORANGE};'
            f'font-size:12.5px;letter-spacing:.04em;color:{_BD_GRAY}">'
            f'알리익스프레스 한국 마케팅팀 · KOL Partnership</p>')


def _bd_linkify(escaped: str) -> str:
    """把已转义文本里的裸链接变成可点超链接（邮箱粘完直接能点）。"""
    # 长链接在小屏（320px）会撑破版面，这里允许它在任意位置断行
    return _BD_URL_RE.sub(lambda m: f'<a href="{m.group(1)}" style="color:{_BD_RED};'
                                    f'text-decoration:none;font-weight:600;'
                                    f'word-break:break-all;overflow-wrap:anywhere">{m.group(1)}</a>', escaped)


def bd_email_to_html(text: str) -> str:
    """BD 邮件纯文本 → 品牌化 HTML：顶部 AliExpress 字标＋橙色分隔线，
    四个【 ■ … 】变底色加粗大标题，1) 2) 3) 条目加粗、编号品牌红，카카오톡 做成胶囊，落款加线。
    只改排版，文字一个字不动；纯文本版仍是另一个复制按钮。"""
    out, para = [], []
    seq = 0   # 当前小节内的条目序号，遇到新标题归零

    def flush():
        if para:
            body = "<br>".join(_bd_linkify(html_lib.escape(l.strip())) for l in para)
            first = para[0].strip()
            if first.startswith("안녕하세요,"):
                out.append(f'<p style="margin:0 0 14px;font-size:16.5px;font-weight:700;'
                           f'line-height:1.7;color:{_BD_DEEP}">{body}</p>')
            elif first == "감사합니다.":
                out.append(f'<p style="margin:26px 0 2px;font-size:15px;font-weight:700;'
                           f'color:{_BD_DEEP}">{body}</p>')
            elif _BD_SIGN_RE.match(first):
                red = html_lib.escape("알리익스프레스")
                rest = html_lib.escape(first[len("알리익스프레스"):])
                out.append(f'<p style="margin:0 0 6px;padding-top:2px;font-size:15px;'
                           f'font-weight:800;color:{_BD_DEEP}">'
                           f'<span style="color:{_BD_RED}">{red}</span>{rest}</p>')
            else:
                out.append(f"<p {_BD_P}>{body}</p>")
            para.clear()

    def item(num: str, title: str):
        # 带链接的条目：只加粗文字部分，链接保持正常字重
        linked = _bd_linkify(html_lib.escape(title))
        cut = linked.find("<a ")
        body = (f'{linked[:cut].rstrip(" :：")}' if cut > 0 else linked)
        tail = f' : {linked[cut:]}' if cut > 0 else ""
        out.append(f'<p style="margin:15px 0 5px;font-size:15px;line-height:1.7">'
                   f'<strong style="color:{_BD_RED}">{num}</strong> '
                   f'<strong style="color:{_BD_DEEP}">{body}</strong>{tail}</p>')

    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            flush()
            continue
        stripped = line.strip()
        head = _BD_HEADING_RE.match(stripped) or (
            re.match(r"^■\s*(.+)$", stripped) if stripped.startswith("■") else None)
        if head:
            flush()
            seq = 0
            title = head.group(1).replace("■", "").strip()
            out.append(f'<p {_BD_H}><span style="color:{_BD_ORANGE}">■</span> '
                       f'{_bd_linkify(html_lib.escape(title))}</p>')
            continue
        kakao = _BD_KAKAO_RE.match(stripped)
        if kakao:
            flush()
            out.append(f'<p style="margin:18px 0 6px"><span style="display:inline-block;'
                       f'background:#fff3d6;border:1px solid {_BD_GOLD};border-radius:980px;'
                       f'padding:8px 16px;font-size:14.5px;font-weight:700;color:{_BD_DEEP}">'
                       f'카카오톡 ID&nbsp;&nbsp;{html_lib.escape(kakao.group(1).strip())}</span></p>')
            continue
        item_m = _BD_ITEM_RE.match(stripped)
        if item_m:
            flush()
            seq += 1
            item(item_m.group(1), item_m.group(2).strip())
            continue
        # AI 定制版偶尔还会用 ▪／• 开头，这里按顺序补成编号，不至于排版塌掉
        legacy = re.match(r"^[▪•·]\s*(.*)$", stripped)
        if legacy:
            flush()
            seq += 1
            item(f"{seq})", legacy.group(1).strip())
            continue
        para.append(line if para else line.lstrip())
    flush()
    return ('<div style="word-break:keep-all;font-family:-apple-system,BlinkMacSystemFont,'
            "'Apple SD Gothic Neo','Malgun Gothic',sans-serif;max-width:700px;color:"
            + _BD_INK + '">' + _BD_HEAD + "".join(out) + "</div>")


def _rich_copy_button(html_body: str, plain_body: str, height: int = 44):
    """一个按钮把「带格式的邮件正文」放进剪贴板（text/html + text/plain 双份）。
    粘进企业邮箱/Gmail 就是真加粗高亮标题；不支持富文本的地方自动退化成纯文本。"""
    payload = json.dumps({"h": html_body, "t": plain_body},
                         ensure_ascii=False).replace("<", "\\u003c")
    components.html(f"""
<style>
  .rb{{font:13px -apple-system,BlinkMacSystemFont,'SF Pro Text','PingFang SC',sans-serif;
      padding:6px 14px;border-radius:980px;border:1px solid #0071e3;background:#0071e3;
      color:#fff;font-weight:500;cursor:pointer;letter-spacing:-0.01em}}
  .rb:hover{{background:#0077ed}}
  #rt{{font:12px -apple-system,BlinkMacSystemFont,'SF Pro Text','PingFang SC',sans-serif;
      color:#248a3d;vertical-align:middle;margin-left:8px}}
</style>
<button class="rb" onclick="rc()">📋 复制富文本版正文（标题加粗高亮）</button><span id="rt"></span>
<script>
const SRC = {payload};
function rtip(msg, ok) {{
  const t = document.getElementById('rt');
  t.style.color = ok ? '#248a3d' : '#c1271d';
  t.innerText = (ok ? '✅ ' : '⚠️ ') + msg;
}}
function fallbackExec() {{
  // 老浏览器/非安全上下文：选中一段 contenteditable 再 execCommand，同样带格式
  const box = document.createElement('div');
  box.contentEditable = 'true';
  box.innerHTML = SRC.h;
  box.style.cssText = 'position:fixed;left:-9999px;top:0';
  document.body.appendChild(box);
  const range = document.createRange();
  range.selectNodeContents(box);
  const sel = window.getSelection();
  sel.removeAllRanges(); sel.addRange(range);
  let ok = false;
  try {{ ok = document.execCommand('copy'); }} catch (e) {{}}
  sel.removeAllRanges(); document.body.removeChild(box);
  return ok;
}}
async function rc() {{
  try {{
    if (navigator.clipboard && window.ClipboardItem) {{
      await navigator.clipboard.write([new ClipboardItem({{
        'text/html': new Blob([SRC.h], {{type: 'text/html'}}),
        'text/plain': new Blob([SRC.t], {{type: 'text/plain'}})
      }})]);
      rtip('富文本已复制，去邮箱 ⌘V', true); return;
    }}
  }} catch (e) {{}}
  if (fallbackExec()) {{ rtip('富文本已复制（备用方式），去邮箱 ⌘V', true); return; }}
  try {{
    await navigator.clipboard.writeText(SRC.t);
    rtip('这个浏览器只能复制纯文本版', false); return;
  }} catch (e) {{ rtip('浏览器拦了剪贴板，用下方手动复制块', false); }}
}}
</script>""", height=height)


# ---------- 手动补录邮箱 / 一键跳转企业邮箱 ----------
_COMPOSE_BASE = "https://webmail.alibaba-inc.com/alimail/entries/v5.1/compose"
# alimail 的 compose 参数名没有公开文档，多拼几个候选：认识的会生效，
# 不认识的会被忽略，省得换个同事/换个版本链接就废了
_COMPOSE_TO_KEYS = ("to", "mailTo", "recipients")
_COMPOSE_SUBJECT_KEYS = ("subject", "theme")
_EMAIL_RE = re.compile(r"[^@\s;，、]+@[^@\s;，、]+\.[A-Za-z]{2,}")


def _norm_email_list(val) -> list:
    """档案里的 emails 有两种形态：搜索结果=list，库记录=逗号拼接 str。统一成 list。"""
    if isinstance(val, str):
        return _EMAIL_RE.findall(val)
    if isinstance(val, (list, tuple)):
        out = []
        for v in val:
            out.extend(_EMAIL_RE.findall(str(v)))
        return out
    return []


def _parse_emails_text(text: str) -> tuple:
    """输入框文本 -> (合法邮箱 list, 异常提示)。去重保序，大小写算同一个。"""
    out, seen, bad = [], set(), []
    for token in re.split(r"[,;，、;\s]+", (text or "").strip()):
        token = token.strip().strip("<>").rstrip(".。")
        if not token:
            continue
        if token.lower() in seen:
            continue
        if _EMAIL_RE.fullmatch(token):
            seen.add(token.lower())
            out.append(token)
        else:
            bad.append(token)
    return out, (f"「{'、'.join(bad)}」不是有效邮箱" if bad else "")


def _compose_url(to: str, subject: str = "") -> str:
    pairs = [(k, to) for k in _COMPOSE_TO_KEYS if to]
    pairs += [(k, subject) for k in _COMPOSE_SUBJECT_KEYS if subject]
    if not pairs:
        return _COMPOSE_BASE
    return _COMPOSE_BASE + "?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in pairs)


def _one_click_copy(items: list, height: int = 46):
    """一排「点一下直接进剪贴板」的按钮（items = [(文案, 内容), ...]，首项高亮）。
    Streamlit 1.60 的 components iframe 带 allow=clipboard-write 且是同域 srcdoc，
    实测可写剪贴板；万一被拦再退 execCommand，都不行就提示用下方手动复制块。"""
    data = {str(i): text for i, (_label, text) in enumerate(items)}
    # 用 json 塞进 JS 常量，顺手把 "<" 转义掉，避免正文里的尖括号截断 script
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    btns = "".join(
        f'<button class="kb{" kb-p" if i == 0 else ""}" onclick="go({i},this)">{html_lib.escape(label)}</button>'
        for i, (label, _text) in enumerate(items)
    )
    components.html(f"""
<style>
  .kb{{font:13px -apple-system,BlinkMacSystemFont,'SF Pro Text','PingFang SC',sans-serif;
      padding:6px 14px;margin:0 8px 0 0;letter-spacing:-0.01em;
      border-radius:980px;border:1px solid rgba(0,0,0,.10);background:#fff;
      color:#1d1d1f;cursor:pointer;
      transition:background-color .3s cubic-bezier(.28,.11,.32,1),color .3s}}
  .kb:hover{{background:rgba(0,0,0,.045)}}
  .kb-p{{background:#0071e3;border-color:#0071e3;color:#fff;font-weight:500}}
  .kb-p:hover{{background:#0077ed}}
  #tip{{font:12px -apple-system,BlinkMacSystemFont,'SF Pro Text','PingFang SC',sans-serif;
       color:#248a3d;vertical-align:middle}}
</style>
{btns}<span id="tip"></span>
<script>
const DATA = {payload};
function say(msg, ok) {{
  const t = document.getElementById('tip');
  t.style.color = ok ? '#248a3d' : '#c1271d';
  t.innerText = (ok ? '✅ ' : '⚠️ ') + msg;
}}
async function go(key, el) {{
  const text = DATA[key] || '';
  if (!text) {{ say('这一项是空的', false); return; }}
  try {{
    if (navigator.clipboard && window.isSecureContext) {{
      await navigator.clipboard.writeText(text); say('已复制，直接去邮箱粘贴', true); return;
    }}
  }} catch (e) {{}}
  try {{
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.left = '-9999px';
    document.body.appendChild(ta); ta.focus(); ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    if (ok) {{ say('已复制，直接去邮箱粘贴', true); return; }}
  }} catch (e) {{}}
  say('浏览器拦了剪贴板，请用下方「手动复制」', false);
}}
</script>
""", height=height)


def _save_dialog_emails(rec: dict, text: str, in_lib: bool, naver: bool = False) -> tuple:
    """把弹窗里手填的邮箱写回网红档案。
    已入库 -> 直接更新该表的 emails 字段；未入库 -> 暂存在本次搜索结果里，
    点「加入网红库」/「入库+标已发邮件」时由 add_influencer 一并落库。
    返回 (是否已落库, 提示文案)。"""
    emails, err = _parse_emails_text(text)
    if err:
        return False, f"⚠️ {err}，改一下再点存档"
    if not emails:
        return False, "⚠️ 没识别到邮箱，直接把主页看到的地址粘进来就行（多个用逗号隔开）"

    joined = ", ".join(emails)
    cid = rec.get("channel_id", "")
    # 顺手改掉本次会话里的引用：卡片和下方「去发邮件」立刻能用
    rec["emails"] = joined if in_lib else emails

    db = get_naver_db() if naver else get_db()
    if db:
        if db.update_emails(cid, joined):
            _invalidate_lib_caches()
            return True, f"✅ 已存档 {len(emails)} 个邮箱到「{rec.get('channel_name', '该博主')}」的网红档案"
        if in_lib:
            return False, "⚠️ 档案没找到这条记录（可能刚被别人移除），邮箱未能保存"
        return False, (f"✉️ 已填好 {len(emails)} 个邮箱（该博主还没入库）。"
                       "点卡片上的「✅ 加入网红库」或「📧 入库+标已发邮件」时会一并存档")

    pool = st.session_state.local_db_naver if naver else st.session_state.local_db
    hit = 0
    for row in pool:
        if row.get("channel_id") == cid:
            row["emails"] = joined
            hit += 1
    if hit:
        return True, "✅ 邮箱已保存到本地库"
    return False, f"✉️ 已填好 {len(emails)} 个邮箱，点「加入网红库」时一并存档"


@st.dialog("📧 BD邮件草稿", width="large")
def bd_email_dialog(rec, in_lib: bool = False, naver: bool = False):
    """弹窗展示个性化 BD 邮件：秒开模板版，可一键AI定制；主题可改，正文一键复制。"""
    cid = rec.get("channel_id", "")
    # 落款优先用"邮件署名"（韩文/英文名），没填才回退到内部中文名
    sender = st.session_state.config.get("sender_name", "") or st.session_state.user_name
    kkt = st.session_state.config.get("kkt_id", "")
    subj_t, body_t = generate_email_draft(rec, sender, kkt)
    sk, bk = f"dlg_subj_{cid}", f"dlg_body_{cid}"
    st.session_state.setdefault(sk, subj_t)
    st.session_state.setdefault(bk, body_t)

    st.caption("已自动填入该博主信息和你的专属署名。想要更定制的版本，点「✨ 一键AI定制」。")

    # ---------- 收件人邮箱：抓取为空/抓错时可手动补录，并写回网红档案 ----------
    mail_key = f"dlg_mail_{cid}"
    st.session_state.setdefault(mail_key, ", ".join(_norm_email_list(rec.get("emails"))))
    m_in, m_btn = st.columns([4, 1])
    with m_in:
        st.text_input(
            "📩 收件人邮箱（挖不到就手动填）",
            key=mail_key,
            placeholder="例：creator@gmail.com，多个用逗号分隔",
            help="KOL Finder 抓不到邮箱时，打开博主主页把邮箱抄过来粘在这里。"
                 "已入库的博主点「💾 存档」直接写进网红档案（导出表、YTS 都会带上）；"
                 "还没入库的先填着，点「加入网红库」时会一并存档。",
        )
    with m_btn:
        st.write("")
        do_save_mail = st.button("💾 存档", key=f"save_mail_{cid}", use_container_width=True,
                                 help="只更新邮箱字段，不动状态和排序")
    if do_save_mail:
        _mail_ok, _mail_msg = _save_dialog_emails(rec, st.session_state[mail_key], in_lib, naver)
        (st.success if _mail_ok else st.info)(_mail_msg)

    req = st.text_input(
        "✍️ 附加要求（可选 · 写给AI看）",
        key=f"aimail_req_{cid}",
        placeholder="例：语气更活泼 / 强调制作费可谈 / 这是第二次跟进，上封邮件对方没回",
    )

    c1, c2 = st.columns([1, 2])
    with c1:
        ai_btn = st.button("✨ 一键AI定制", key=f"aimail_{cid}", use_container_width=True)
    with c2:
        st.caption("🤖 AI 按该博主垂类/标签+你的附加要求定制开头和「为什么选你」，模板骨架与关键信息不变")
    if ai_btn:
        with st.spinner("🤖 AI 正在定制这封邮件…"):
            s2, b2, err = generate_bd_email_ai(rec, sender, kkt, body_t, extra_req=req)
        if err:
            st.warning(f"AI 定制没成功（{err}），已保留模板版")
        else:
            st.session_state[sk] = s2
            st.session_state[bk] = b2
            st.toast("✅ AI 定制完成，可继续微调后复制")

    st.text_input("邮件主题（可改）", key=sk)

    with st.expander("✏️ 微调正文（可选 · 展开编辑）"):
        st.text_area("正文", key=bk, height=240, label_visibility="collapsed")
        st.caption("改完后，下方复制块会同步更新")

    # ---------- 发出去：一键复制 + 跳转企业邮箱 ----------
    to_all = ", ".join(_norm_email_list(rec.get("emails")))
    subj_now = st.session_state[sk]
    body_now = st.session_state[bk]
    st.divider()
    st.markdown("##### 📤 发出去（点一下就直接复制好，去邮箱 ⌘V）")
    _rich_copy_button(bd_email_to_html(body_now), body_now)
    st.caption("富文本版＝四个小标题带底色加粗放大、条目编号加粗、链接可点；粘进企业邮箱直接用。"
               "想全篇素净就用下面的纯文本版。")
    _one_click_copy([
        ("📋 一键复制整封（收件人+主题+正文）",
         f"收件人：{to_all}\n主题：{subj_now}\n\n{body_now}"),
        ("复制收件人", to_all),
        ("复制主题", subj_now),
        ("复制正文", body_now),
    ])
    if to_all:
        st.markdown(f"[📤 去发邮件（新标签打开企业邮箱）]({_compose_url(to_all, subj_now)})")
        st.caption("跳转能自动带上收件人和主题；正文没法通过外链塞进去，点上面的「复制正文」再粘。")
    else:
        st.info("还没有收件人邮箱：打开博主主页抄一个，填到最上面点「💾 存档」，这里就会出现「📤 去发邮件」跳转。")
    with st.expander("🛟 提示「浏览器拦了剪贴板」时用这个：手动复制块"):
        c_to, c_sub = st.columns(2)
        with c_to:
            st.markdown("**收件人**")
            st.code(to_all or "（未填写）", language=None)
        with c_sub:
            st.markdown("**主题**")
            st.code(subj_now, language=None)
        st.markdown("**正文**")
        st.code(body_now, language=None)


@st.dialog("🗑 从库中移除", width="small")
def _remove_confirm_dialog(rec):
    """单条删除二次确认弹窗：手滑点 🗑 不会直接丢数据。"""
    name = rec.get("channel_name", "未知") or "未知"
    st.warning(f"确定要把「{name}」从网红库移除吗？")
    st.caption("将从网红库隐藏（软删除），YTS 同步不会再自动恢复；如确需彻底删除请联系管理员。")
    c_ok, c_no = st.columns(2)
    with c_ok:
        do_ok = st.button("确定移除", type="primary", use_container_width=True)
    with c_no:
        do_no = st.button("取消", use_container_width=True)
    if do_no:
        st.rerun()
    if do_ok:
        _db = get_db()
        cid = rec.get("channel_id", "")
        if _db:
            _db.remove(cid)
        else:
            st.session_state.local_db = [
                r for r in st.session_state.local_db if r.get("channel_id") != cid]
        _invalidate_lib_caches()
        st.session_state["_status_change_msg"] = f"🗑 已移除「{name}」"
        st.rerun()


# 导入失败原因的展示顺序（常见的排前面）
_FAIL_REASON_ORDER = [
    "频道已不存在（YouTube 查无此号）",
    "格式无法识别（不是频道链接/handle）",
    "视频链接失效，反查不到所属频道",
]


def _show_import_failures(failed_lines: list, reasons: dict):
    """导入失败行按原因分组展示，使用者一眼看出哪些该改格式、哪些是频道没了。"""
    if not failed_lines:
        return
    groups: dict = {}
    for line in failed_lines:
        groups.setdefault(reasons.get(line, "其他原因"), []).append(line)
    ordered = [r for r in _FAIL_REASON_ORDER if r in groups]
    ordered += [r for r in groups if r not in _FAIL_REASON_ORDER]
    parts = []
    for reason in ordered:
        lines = groups[reason]
        parts.append(f"**{reason}** · {len(lines)} 行\n" + "\n".join(f"· {l}" for l in lines))
    st.warning("以下行导入失败：\n\n" + "\n\n".join(parts))


# ---------- 缩略图服务端代理 ----------
# 浏览器（尤其国内网络）常常直连不了 YouTube 图床 i.ytimg.com，
# 改成服务器端下载、base64 内嵌到页面里；云上服务器在海外，必然可达。
_THUMB_CACHE: dict = {}     # url -> (data_uri, 失败后允许重试的时间戳)；成功记 0
_THUMB_FAIL_RETRY = 600     # 抓失败的封面 10 分钟后重试（图床抖动 / 视频刚上传没出图）
_THUMB_MAX = 800            # 上限：base64 图很占内存，长会话不能无限涨
_THUMB_DEAD_UNTIL = 0.0     # 整批抓不到时的冷却，到期后再试，而不是永久关掉


def _thumb_cached_uri(url):
    """缓存里可用的那条 uri（失败项过期后视为没有）"""
    hit = _THUMB_CACHE.get(url)
    if not hit:
        return None
    uri, retry_at = hit
    if uri is None and retry_at and time.time() < retry_at:
        return None
    return uri


def _thumb_data_uris(urls: list) -> list:
    global _THUMB_DEAD_UNTIL
    now = time.time()
    if now < _THUMB_DEAD_UNTIL:
        return [None for _ in urls]
    todo = [u for u in urls if u and (u not in _THUMB_CACHE
                                      or (_THUMB_CACHE[u][0] is None
                                          and now >= _THUMB_CACHE[u][1]))]
    if todo:
        def _fetch(u):
            for verify in (True, False):
                try:
                    r = requests.get(u, timeout=5, verify=verify)
                    if r.status_code == 200 and r.content:
                        return u, f"data:image/jpeg;base64,{base64.b64encode(r.content).decode()}"
                except Exception:
                    continue
            return u, None
        with ThreadPoolExecutor(max_workers=10) as ex:
            for u, uri in ex.map(_fetch, todo):
                _THUMB_CACHE[u] = (uri, 0 if uri else now + _THUMB_FAIL_RETRY)
        if all(_THUMB_CACHE.get(u, (None, 0))[0] is None for u in todo):
            # 这批一张都没抓到，说明服务器也够不到图床：冷却 10 分钟，期间不再拖慢页面
            _THUMB_DEAD_UNTIL = now + _THUMB_FAIL_RETRY
        if len(_THUMB_CACHE) > _THUMB_MAX:
            for k in [k for k, v in list(_THUMB_CACHE.items()) if v[0] is None][:300]:
                _THUMB_CACHE.pop(k, None)
            if len(_THUMB_CACHE) > _THUMB_MAX:
                _THUMB_CACHE.clear()   # 成功项也堆爆了就整体重来，命中率让位给内存
    return [_thumb_cached_uri(u) for u in urls]


def _render_result_card(ch: dict, rank: int, key_prefix: str):
    """渲染一张搜索结果卡片 + 操作按钮（主列表和待定区共用）。
    key_prefix 用于区分区域，避免按钮 key 冲突。"""
    score = ch["scores"]["total"]
    score_class = "score-high" if score >= 70 else ("score-mid" if score >= 50 else "score-low")
    commercial = ch.get("commercial_history", {})
    has_comm = commercial.get("has_commercial", False)
    emails = _norm_email_list(ch.get("emails", []))
    email_display = emails[0] if emails else "未公开"
    thumbnails = ch.get("recent_thumbnails", [])

    # 缩略图HTML（服务器端下载内嵌，浏览器不用直连YouTube图床）
    thumb_html = ""
    if thumbnails:
        items = ""
        _urls = _thumb_data_uris([t["url"] for t in thumbnails[:2]])
        for t, _u in zip(thumbnails[:2], _urls):
            if not _u:
                continue
            items += f'<div class="thumb-item"><img src="{_u}" alt="" loading="lazy" decoding="async"><span>{t["date"]}</span></div>'
        if items:
            thumb_html = f'<div class="thumb-row">{items}</div>'

    # 商业化标记
    comm_html = ""
    if has_comm:
        evidence = ", ".join(commercial.get("evidence", [])[:3])
        comm_html = f'<span class="commercial-badge">💰 有商业合作 ({_safe(evidence)})</span>'

    # AI 双垂类 + 相关度 + 关键词标签（内容垂类=拍什么 / 带货垂类=挂什么链接）
    content_cat = ch.get("ai_content_category", "") or ch.get("content_category", "")
    commerce_cat = ch.get("category", "") or "未判定"
    rel_html = ""
    if ch.get("ai_analyzed"):
        rel_html = f'<span class="rel-badge">🎯 AI相关度 {ch.get("ai_relevance", "-")}</span>'
    tag_html = "".join(
        f'<span class="ai-tag">#{_safe(t)}</span>' for t in (ch.get("ai_tags") or [])[:2]
    )

    # 代表视频标题（清理特殊符号，防止破坏排版）
    titles_clean = " / ".join(_safe(t) for t in ch.get("recent_titles", [])[:3])

    # 均播小字：有长/短拆分时带上（旧数据没这俩字段就只显示总数）
    _lv, _sv = ch.get("avg_views_long"), ch.get("avg_views_short")
    if _lv is not None and _sv is not None and (_lv or _sv):
        _sc = int(ch.get("shorts_count") or 0)
        _views_k = f"近10条均播｜长 {_lv:,}·短 {_sv:,}" + (f"（{_sc}条Shorts）" if _sc else "")
    else:
        _views_k = "近10条均播"

    _render_html(f"""
    <div class="channel-card">
        <div class="card-head">
            <div style="display:flex; align-items:flex-start;">
                <span class="rank-circle">{rank}</span>
                <div>
                    <div class="card-name">{_safe(ch['channel_name'])}</div>
                    <div class="tag-row" style="margin-top:8px; margin-bottom:0;">
                        <span class="cat-tag" title="内容垂类：频道在拍什么">🎬 {_safe(content_cat) if content_cat else '内容垂类待判定'}</span>
                        <span class="cat-tag" title="带货垂类：适合挂哪类商品链接">🛍 {_safe(commerce_cat)}</span>
                        {rel_html}
                        {tag_html}
                        {comm_html}
                    </div>
                </div>
            </div>
            <div style="display:flex; align-items:center; gap:14px;">
                <span class="score-badge {score_class}">{score}</span>
                <div class="card-links">
                    <a class="link-home" href="{ch['channel_url']}" target="_blank">主页 ↗</a><br>
                    <a class="link-about" href="{ch.get('about_url', ch['channel_url'])}" target="_blank">简介页 ↗</a>
                </div>
            </div>
        </div>
        <div class="stat-grid">
            <div class="stat-pill stat-p1">📺 {ch['subscribers']:,}<span class="k">订阅数</span></div>
            <div class="stat-pill stat-p2">👁 {ch['avg_views_30d']:,}<span class="k">{_views_k}</span></div>
            <div class="stat-pill stat-p3">📈 {ch['view_sub_ratio']}%<span class="k">播/订比</span></div>
            <div class="stat-pill stat-p4">🕐 {ch['last_upload_days_ago']}天前<span class="k">最近更新</span></div>
        </div>
        <div class="email-line">📧 联系邮箱 <span class="email-chip">{_safe(email_display)}</span></div>
        <div class="titles-line">代表视频：{titles_clean}</div>
        <div class="score-detail-line">
            评分明细 · 垂类{ch['scores']['relevance']} ＋ 数据{ch['scores']['data_health']} ＋
            活跃{ch['scores']['frequency']} ＋ 商业{ch['scores']['commercial']}
        </div>
        {thumb_html}
    </div>
    """)

    # 操作按钮
    col_a1, col_a1b, col_a2, col_a2b, col_a3 = st.columns([1, 1.5, 0.8, 0.8, 1.25])
    with col_a1:
        if st.button("✅ 加入网红库", key=f"{key_prefix}add_{rank}", use_container_width=True):
            db = get_db()
            if db:
                if db.exists(ch["channel_id"]):
                    # 已在库中（如"新发现"过7天冷却期后重新被搜到）：
                    # 不能重复插入（会撞唯一约束），改为刷新数据+重置为「新发现」
                    _ok_add = db.update_status(ch["channel_id"], "新发现")
                    _msg_add = (f"「{ch['channel_name']}」已在库中，已重新标记为「新发现」"
                                + _lib_row_hint(db, ch["channel_id"], True))
                else:
                    _ok_add = db.add_influencer(ch, st.session_state.user_name)
                    _msg_add = f"已加入网红库：「{ch['channel_name']}」标记为「新发现」"
                if _ok_add:
                    st.success(_msg_add)
                    _invalidate_lib_caches()
                else:
                    st.error(f"添加失败：{db.last_error or '未知错误，请检查数据库连接'}")
            else:
                # 本地模式：已在库则重置状态，不在库则新增
                _hit = [lr for lr in st.session_state.local_db if lr.get("channel_id") == ch["channel_id"]]
                if _hit:
                    _apply_status_date(_hit[0], "新发现")
                    st.success(f"「{ch['channel_name']}」已在库中，已重新标记为「新发现」（本地模式）")
                else:
                    ch["status"] = "新发现"
                    ch["status_date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    ch["discovered_by"] = st.session_state.user_name
                    st.session_state.local_db.append(ch)
                    st.success(f"已加入网红库：「{ch['channel_name']}」标记为「新发现」（本地模式）")
                _get_dedup_records.clear()
    with col_a1b:
        if st.button("📧 入库+标已发邮件", key=f"{key_prefix}addmail_{rank}", use_container_width=True,
                     help="一步完成：加入网红库并直接标记「已发邮件」（自动记录发邮件日期；"
                          "归属人同步写进 YTS 合作表）"):
            _db_m = get_db()
            _ok_m = False
            _was_m = False
            if _db_m:
                if _db_m.exists(ch["channel_id"]):
                    # 已在库中：直接改状态（不能重复插入，会撞唯一约束）
                    _was_m = True
                    _ok_m = _db_m.update_status(ch["channel_id"], "已发邮件")
                    if _ok_m:
                        # 已在库再发邮件：归属也覆盖成当前登录人（Phase 2）
                        _stamp_owner(_db_m, ch["channel_id"], st.session_state.user_name,
                                     ch.get("channel_name", ""))
                        # 弹窗里手填过邮箱、但档案里还是空的场合：顺手补上
                        _ml = _norm_email_list(ch.get("emails"))
                        if _ml:
                            _old_m = _db_m.get_record(ch["channel_id"])
                            if _old_m is not None and not _norm_email_list(_old_m.get("emails")):
                                _db_m.update_emails(ch["channel_id"], ", ".join(_ml))
                elif _db_m.add_influencer(ch, st.session_state.user_name):
                    _ok_m = _db_m.update_status(ch["channel_id"], "已发邮件")
                    if _ok_m:
                        _stamp_owner(_db_m, ch["channel_id"], st.session_state.user_name,
                                     ch.get("channel_name", ""))
            else:
                # 本地模式：已在库则改状态，不在库则新增
                _hit = [lr for lr in st.session_state.local_db if lr.get("channel_id") == ch["channel_id"]]
                if _hit:
                    _was_m = True
                    _apply_status_date(_hit[0], "已发邮件")
                else:
                    ch["status"] = "已发邮件"
                    ch["status_date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    ch["email_sent_date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    ch["discovered_by"] = st.session_state.user_name
                    st.session_state.local_db.append(ch)
                _ok_m = True
            if _ok_m:
                _invalidate_lib_caches()
                _flash((f"📧 「{ch['channel_name']}」本来就入库了，本次只把状态改成「已发邮件」"
                        + _lib_row_hint(_db_m, ch["channel_id"], True)) if _was_m
                       else f"📧 「{ch['channel_name']}」已入库并标为「已发邮件」"
                            "（打开网红库时与 YTS 自动对齐）")
                st.session_state.search_results.remove(ch)
                st.rerun()
            else:
                st.error(f"操作失败：{_db_m.last_error if _db_m else '未知错误'}")
    with col_a2:
        if st.button("跳过", key=f"{key_prefix}skip_{rank}", use_container_width=True,
                     help="只从本次结果里隐藏，不做记录：换关键词搜索还会再出现"):
            st.session_state.search_results.remove(ch)
            st.rerun()
    with col_a2b:
        if st.button("🗑 淘汰", key=f"{key_prefix}elim_{rank}", use_container_width=True,
                     help="记入库中标为「已淘汰」：90 天内搜索自动躲开她（换关键词也不会再出现）"):
            _db_e = get_db()
            _ok_e = False
            _was_e = False
            if _db_e:
                if _db_e.exists(ch["channel_id"]):
                    # 已在库中：直接改状态（不能重复插入，会撞唯一约束）
                    _was_e = True
                    _ok_e = _db_e.update_status(ch["channel_id"], "已淘汰")
                elif _db_e.add_influencer(ch, st.session_state.user_name):
                    _ok_e = _db_e.update_status(ch["channel_id"], "已淘汰")
            else:
                # 本地模式：已在库则改状态，不在库则新增
                _hit = [lr for lr in st.session_state.local_db if lr.get("channel_id") == ch["channel_id"]]
                if _hit:
                    _was_e = True
                    _apply_status_date(_hit[0], "已淘汰")
                else:
                    ch["status"] = "已淘汰"
                    ch["status_date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                    ch["discovered_by"] = st.session_state.user_name
                    st.session_state.local_db.append(ch)
                _ok_e = True
            if _ok_e:
                _invalidate_lib_caches()
                st.session_state.search_results.remove(ch)
                _flash(f"🗑 已淘汰「{ch['channel_name']}」：90 天内搜索不再出现"
                       + _lib_row_hint(_db_e, ch["channel_id"], _was_e))
                st.rerun()
            else:
                st.error(f"淘汰失败：{_db_e.last_error if _db_e else '未知错误'}")
    with col_a3:
        if st.button("📧 生成BD邮件", key=f"{key_prefix}genmail_{rank}", use_container_width=True):
            bd_email_dialog(ch)
    st.markdown("")


# ============================================================
# 侧边栏
# ============================================================

with st.sidebar:
    # ---------- 当前登录账号 + 退出 ----------
    st.markdown(f"🔐 已登录：`{st.session_state.get('sb_email','')}`")
    if st.button("退出登录", key="sb_logout", use_container_width=True):
        _sb_clear_session()
        st.rerun()

    # ---------- 名字：下拉快选 / 新成员登记，记住在网址里 ----------
    st.markdown("### 👋 先选个名字")
    st.caption("填一次就行")

    # 从网址参数恢复名字（刷新不丢）
    url_name = st.query_params.get("u", "")
    if url_name and not st.session_state.user_name:
        st.session_state.user_name = url_name

    db_for_members = get_db()
    members = db_for_members.get_members() if db_for_members else []

    NEW = "➕ 我是新成员"
    display_members = list(members)
    if st.session_state.user_name and st.session_state.user_name not in display_members:
        display_members.append(st.session_state.user_name)

    options = display_members + [NEW]
    if st.session_state.user_name in display_members:
        default_idx = display_members.index(st.session_state.user_name)
    else:
        default_idx = len(display_members)  # 默认落在"新成员"

    chosen = st.selectbox("你是谁？", options, index=default_idx, key="who_select")
    # 「记住我」的结果提示放这里：点完会跳回下拉框选中态，写在新成员分支里永远渲染不到
    _render_flash("side_name")

    if chosen == NEW:
        new_name = st.text_input("输入你的名字", key="new_name_input",
                                 placeholder="例如：小美")
        st.caption("✍️ 只有第一次用才需要输，点下面「记住我」后，下次直接选名字")
        if st.button("✅ 记住我", key="save_name", use_container_width=True):
            if new_name.strip():
                _added = True
                if db_for_members:
                    _added = db_for_members.add_member(new_name.strip())
                st.session_state.user_name = new_name.strip()
                st.query_params["u"] = new_name.strip()
                # 清空控件记忆，让下拉框回到"已选中"状态
                for k in ("who_select", "new_name_input"):
                    if k in st.session_state:
                        del st.session_state[k]
                if _added:
                    _flash(f"✅ 已记住「{new_name.strip()}」，下次直接选名字",
                           "success", "side_name")
                else:
                    # 名单没写进去却照样报成功，下次打开她又不在下拉框里
                    _flash(f"⚠️ 这次能用「{new_name.strip()}」，但团队名单没写进去"
                           "（网络问题），下次还得重新输入", "warning", "side_name")
                st.rerun()
            else:
                st.warning("先输入名字哦")
    else:
        if chosen != st.session_state.user_name:
            st.session_state.user_name = chosen
            st.query_params["u"] = chosen

    # ---------- 名单管理：删掉不用/写错的名字 ----------
    if db_for_members and members:
        with st.expander("🗑️ 删除名单里的名字"):
            st.caption("只把名字从下拉框移除；她挖到的网红仍留在库里。想把数据转到新名字下，用下面的「改名字」。")
            _render_flash("side_del")
            removable = [m for m in members if m != st.session_state.user_name]
            if removable:
                del_names = st.multiselect("选要删的名字（可多选）", removable, key="del_members")
                if st.button("🗑️ 删除选中的名字", key="del_members_btn", use_container_width=True):
                    if del_names:
                        if db_for_members.remove_members(del_names):
                            _flash(f"已删除：{' / '.join(del_names)}", "success", "side_del")
                            st.rerun()
                        else:
                            st.error("删除失败，请稍后再试")
                    else:
                        st.warning("先勾选要删的名字")
            else:
                st.caption("没有其他名字可删（自己正在用的名字不能删）")

        with st.expander("✏️ 改名字"):
            st.caption("改名后，旧名下挖到的网红和个人设置会一起搬到新名字下")
            _render_flash("side_ren")
            ren_old = st.selectbox("改谁的名字", members, key="ren_old")
            ren_new = st.text_input("新名字", key="ren_new", placeholder="输入新名字")
            if st.button("✏️ 确认改名", key="ren_btn", use_container_width=True):
                ok, err = db_for_members.rename_member(ren_old, ren_new)
                if ok:
                    new_stripped = ren_new.strip()
                    if st.session_state.user_name == ren_old.strip():
                        st.session_state.user_name = new_stripped
                        st.query_params["u"] = new_stripped
                    for k in ("ren_old", "ren_new", "who_select"):
                        if k in st.session_state:
                            del st.session_state[k]
                    _flash(f"已改成「{new_stripped}」，旧名下的网红和设置也搬好了",
                           "success", "side_ren")
                    st.rerun()
                else:
                    st.error(err)

    if st.session_state.user_name and chosen == st.session_state.user_name:
        pass  # 名字已生效（下拉框会显示选中状态），不再额外弹问候框，保持侧边栏干净

    # ---------- BD邮件身份：署名 + 卡考Talk ID（生成韩语BD邮件时用） ----------
    st.markdown("")
    st.markdown("#### 📧 BD邮件身份")

    _cfg = st.session_state.config
    _ukey = st.session_state.user_name or "guest"
    _bd_gen = int(st.session_state.get("_bd_gen", 0))

    sb_sender = st.text_input(
        "邮件署名",
        value=_cfg.get("sender_name", ""),
        key=f"sb_sender_{_ukey}_{_bd_gen}",
        placeholder="例如：만의 或 Ivy",
        help="BD 邮件落款用这个名字（韩国博主看），不显示你的内部中文名。没填则回退到内部名。",
    )
    if sb_sender and sb_sender != _cfg.get("sender_name", ""):
        st.session_state.config["sender_name"] = sb_sender

    sb_kkt = st.text_input(
        "카카오톡 ID",
        value=_cfg.get("kkt_id", ""),
        key=f"sb_kkt_{_ukey}_{_bd_gen}",
        placeholder="例如：ivy_aliexpress",
        help="BD 邮件末尾附上这个 ID，方便博主加你。",
    )
    if sb_kkt and sb_kkt != _cfg.get("kkt_id", ""):
        st.session_state.config["kkt_id"] = sb_kkt

    if st.button("💾 保存我的BD身份", key="save_bd_id", use_container_width=True):
        st.session_state.config["sender_name"] = sb_sender.strip()
        st.session_state.config["kkt_id"] = sb_kkt.strip()
        _db_id = get_db()
        if _db_id and st.session_state.user_name:
            if _db_id.save_user_settings(st.session_state.user_name, st.session_state.config):
                st.success("✅ BD身份已保存，下次打开自动加载")
            else:
                st.warning("⚠️ 本次生效，但未能存入数据库（刷新后恢复）")
        elif not st.session_state.user_name:
            st.warning("⚠️ 请先在上面选好你的名字，才能保存")
        else:
            st.success("✅ 已保存（本地模式，刷新后恢复）")

    # ---------- YouTube API Key：可记住在自己浏览器，刷新不用重填 ----------
    st.markdown("")
    st.markdown("#### 🔑 YouTube API Key")

    # 浏览器记忆组件：Key 只存在你自己电脑的浏览器里，不上传服务器/数据库
    # 用有界等待的封装，组件加载不出来时最多等 2 秒，不会把整页卡成白屏
    _ls = _browser_store("yt_key_store")
    _stored_key = _ls.getItem("yt_api_key")
    # 打开页面时：浏览器里记住过 Key 且当前还没填，就自动回填
    if _stored_key and not st.session_state.api_key:
        st.session_state.api_key = _stored_key
        st.session_state.quota = QuotaTracker()

    # 粘贴 Key 不再每敲一个字就把整页重演一遍：输入框和按钮包进表单，点一下才生效
    with st.form("yt_key_form", clear_on_submit=False):
        api_key_input = st.text_input(
            "API Key", value=st.session_state.api_key, type="password",
            label_visibility="collapsed", key="yt_key_input",
            help="Google Cloud Console 获取，免费10,000 units/天。粘贴完点下面「应用」或「记住」才生效。",
            placeholder="粘贴你的 YouTube API Key",
        )
        _c_apply, _c_remember, _c_forget = st.columns([1, 1, 1])
        with _c_apply:
            _yt_apply = st.form_submit_button(
                "✅", use_container_width=True,
                help="本次生效（不存进浏览器）。以前是边打字边自动生效，页面会一直闪，现在要点一下")
        with _c_remember:
            _yt_remember = st.form_submit_button(
                "🔒", use_container_width=True,
                help="应用 + 存进你自己电脑的浏览器，刷新不用重填。不上传服务器")
        with _c_forget:
            _yt_forget = st.form_submit_button(
                "🗑", use_container_width=True,
                help="把这个浏览器里记住的 Key 清掉")

    # 下面这些刻意留在表单外：浏览器记忆组件进表单会有读写时序问题
    if _yt_apply or _yt_remember:
        if api_key_input.strip():
            st.session_state.api_key = api_key_input.strip()
            st.session_state.quota = QuotaTracker()
            st.success("✅ Key 已应用，可以开始搜索了")
            if _yt_remember:
                if _ls.setItem("yt_api_key", api_key_input.strip(), key="do_remember") is not False:
                    st.success("✅ 已记住，以后打开自动填好")
                else:
                    st.warning("⚠️ Key 本次已生效，但没存进浏览器，刷新后要重新粘贴。")
        else:
            st.warning("先粘贴 Key 再点哦")
    if _yt_forget:
        _cleared = _ls.deleteItem("yt_api_key", key="do_forget")
        st.session_state.api_key = ""
        st.session_state.quota = QuotaTracker()
        st.warning("已忘掉，下次要重新粘贴" if _cleared is not False
                   else "已清空本次的 Key，但浏览器记忆没加载出来，旧 Key 可能还在")
    _ls_note("YouTube Key")
    st.caption("🔒 只存在你浏览器 · 粘贴后点「应用」")

    # ---------- 如何获取 API Key：点击展开看步骤 ----------
    with st.expander("📖 如何获取 API Key？（点我看步骤）"):
        st.markdown("""
**1.** 打开 **console.cloud.google.com**，用 Google 账号登录

**2.** 顶部选择或新建一个项目（例如叫 KOL-Finder）

**3.** 左侧菜单「API 和服务」→「库」，搜索 **YouTube Data API v3**，点「启用」

**4.** 左侧「凭据」→「+ 创建凭据」→「**API 密钥**」

**5.** 复制密钥粘贴到上面输入框即可（免费 10,000 units/天，够全队用）
""")

    # ---------- Naver API：Cafe/博客挖掘用（记住在自己浏览器） ----------
    st.markdown("")
    st.markdown("#### 🟢 Naver API（Cafe/博客挖掘用）")

    _ls_nv = _browser_store("nv_key_store")
    if not st.session_state.naver_id:
        st.session_state.naver_id = _ls_nv.getItem("nv_client_id") or ""
    if not st.session_state.naver_secret:
        st.session_state.naver_secret = _ls_nv.getItem("nv_client_secret") or ""
    if not st.session_state.naver_proxy:
        st.session_state.naver_proxy = _ls_nv.getItem("nv_proxy") or ""

    # 三个输入框包进表单：粘贴 Naver Key 不再每敲一个字整页重演一次
    with st.form("nv_key_form", clear_on_submit=False):
        _nv_id_in = st.text_input(
            "Client ID", value=st.session_state.naver_id, type="password",
            key="nv_id_input", placeholder="粘贴 Naver Client ID",
            help="developers.naver.com 免费申请，「Cafe/博客挖掘」tab 用")
        _nv_secret_in = st.text_input(
            "Client Secret", value=st.session_state.naver_secret, type="password",
            key="nv_secret_input", placeholder="粘贴 Naver Client Secret")
        _nv_proxy_in = st.text_input(
            "代理（可选，一般留空）", value=st.session_state.naver_proxy,
            key="nv_proxy_input", placeholder="例：socks5h://127.0.0.1:13659",
            help="只有公司网络打不开 Naver 时才需要填；线上网站直接能连，留空即可")
        _cn_apply, _cn_remember, _cn_forget = st.columns([1, 1, 1])
        with _cn_apply:
            _nv_apply = st.form_submit_button(
                "✅", use_container_width=True,
                help="本次生效（不存进浏览器）")
        with _cn_remember:
            _nv_remember = st.form_submit_button(
                "🔒", use_container_width=True,
                help="应用 + 存进你自己电脑的浏览器，刷新不用重填。不上传服务器")
        with _cn_forget:
            _nv_forget = st.form_submit_button(
                "🗑", use_container_width=True,
                help="把这个浏览器里记住的 Naver Key 清掉")

    # 浏览器记忆组件留在表单外，避免读写时序问题
    if _nv_apply or _nv_remember:
        if _nv_id_in.strip() and _nv_secret_in.strip():
            st.session_state.naver_id = _nv_id_in.strip()
            st.session_state.naver_secret = _nv_secret_in.strip()
            st.session_state.naver_proxy = _nv_proxy_in.strip()
            st.success("✅ Naver Key 已应用")
            if _nv_remember:
                # 代理留空时 setItem 本来就会跳过，不能拿它的返回值判断成败
                _nv_ok = _ls_nv.setItem("nv_client_id", _nv_id_in.strip(), key="nv_do_remember1")
                _ls_nv.setItem("nv_client_secret", _nv_secret_in.strip(), key="nv_do_remember2")
                if _nv_proxy_in.strip():
                    _ls_nv.setItem("nv_proxy", _nv_proxy_in.strip(), key="nv_do_remember3")
                if _nv_ok is not False:
                    st.success("✅ 已记住，以后刷新自动填好")
                else:
                    st.warning("⚠️ Naver Key 本次已生效，但没存进浏览器，刷新后要重新粘贴。")
        else:
            st.warning("先把 Client ID 和 Secret 都粘贴好再点哦")
    if _nv_forget:
        _nv_clear = _ls_nv.deleteItem("nv_client_id", key="nv_do_forget1")
        _ls_nv.deleteItem("nv_client_secret", key="nv_do_forget2")
        _ls_nv.deleteItem("nv_proxy", key="nv_do_forget3")
        st.session_state.naver_id = ""
        st.session_state.naver_secret = ""
        st.session_state.naver_proxy = ""
        st.warning("已忘掉，下次要重新粘贴" if _nv_clear is not False
                   else "已清空本次的 Naver Key，但浏览器记忆没加载出来，旧 Key 可能还在")
    _ls_note("Naver Key")
    st.caption("🔒 只存在你浏览器 · 免费 25,000 次/天")

    with st.expander("📖 如何申请 Naver Key？（免费，点我看步骤）"):
        st.markdown("""
**1.** 打开 **developers.naver.com**，用你的 Naver 账号登录

**2.** 顶部菜单点「**API 활용**」→「**애플리케이션 등록**」（应用注册）

**3.** 应用名随便填（比如 `kolfinder`），其他保持默认，点注册

**4.** 注册好后页面会显示 **Client ID** 和 **Client Secret**，分别粘贴到上面两个框

**5.** 点「记住」即可（免费每天 25,000 次搜索，全队够用）
""")

    # ---------- 公共库：已写死在代码里，只显示状态 ----------
    st.markdown("")
    st.markdown("#### 🗄 团队公共库")
    db = get_db()
    if SUPABASE_KEY == "PASTE_YOUR_ANON_KEY_HERE":
        st.warning("⚠️ 还没配置公共库，请联系管理员填Key")
    elif db:
        st.success("✅ 已连上，全队共享")
        st.caption("大家挖到的博主都存在这里，自动同步、自动去重，不用你配置。")
    else:
        st.error("❌ 连接失败，请联系管理员")

    # ---------- 配额（精简成一行小字，去掉标题和进度条） ----------
    quota = st.session_state.quota
    st.caption(f"📊 今日已用 {quota.used:,} / {QuotaTracker.DAILY_LIMIT:,} units")
    if quota.remaining < 500:
        st.warning("⚠️ 配额即将用完")


# ---------- 加载个人筛选设置（切换名字时从数据库读取，互不干扰） ----------
if st.session_state.user_name:
    _loaded_for = st.session_state.get("_settings_loaded_for", "")
    if _loaded_for != st.session_state.user_name:
        _db_settings = get_db()
        if _db_settings:
            _personal = _db_settings.get_user_settings(st.session_state.user_name)
            if _personal:
                # 用个人设置覆盖默认值（支持部分字段，缺的用默认）
                _merged = DEFAULT_CONFIG.copy()
                _merged.update({k: v for k, v in _personal.items() if k in _merged})
                if "weights" in _personal:
                    _merged["weights"] = {**DEFAULT_CONFIG["weights"], **_personal["weights"]}
                if "dedup_rules" in _personal:
                    _merged["dedup_rules"] = {**DEFAULT_CONFIG["dedup_rules"], **_personal["dedup_rules"]}
                # 一次性回收：老档案里存着"同族变体"时代的字段，说明这份设置是有变体那版写的，
                # 里面的召回方式/页数要按恢复后的老口径重来（只影响这类档案，保存一次后不再触发）
                if "variant_count" in _personal or "expand_keyword" in _personal:
                    _merged["recall_mode"] = DEFAULT_CONFIG["recall_mode"]
                    _merged["results_per_keyword"] = DEFAULT_CONFIG["results_per_keyword"]
                    _merged["channel_results"] = DEFAULT_CONFIG["channel_results"]
                    _merged["window_days"] = DEFAULT_CONFIG["window_days"]
                    _merged["_mining_reset"] = True
                # BD邮件身份（署名 + 卡考Talk ID）也从个人档案恢复
                _merged["sender_name"] = _personal.get("sender_name", "")
                _merged["kkt_id"] = _personal.get("kkt_id", "")
                # 网红库显示模式（卡片/列表）也从个人档案恢复，默认列表
                _merged["view_mode"] = _personal.get("view_mode", "list")
                st.session_state.config = _merged
                # 修复"BD身份记不住"：读档后给两个 BD 输入框换 key，让它们带存过的 value 重建显示
                # （不能直接写输入框的 session_state，否则 Streamlit 报"widget 已创建不可改"）
                st.session_state._bd_gen = int(st.session_state.get("_bd_gen", 0)) + 1
        st.session_state._settings_loaded_for = st.session_state.user_name
        # 加载完刷新一次，让侧边栏"BD邮件身份"立刻显示当前身份的值
        st.rerun()


# ============================================================
# 主区域
# ============================================================

# 完整关键词库（全队共享版，只读一次，供下面所有页面用）
KW_LIB = get_full_keyword_library()

st.markdown("""
<div class="app-hero">
    <div class="hero-logo">✦</div>
    <div class="hero-title">KOL Finder</div>
    <div class="hero-sub">韩国 YouTube · Naver 网红挖掘｜自动验活 · 智能评分</div>
</div>
""", unsafe_allow_html=True)
st.markdown("")

tab_search, tab_mail, tab_naver, tab_database, tab_import, tab_settings = st.tabs([
    "🔎 搜索挖掘", "✉️ 贴链接邀约", "☕ Naver挖掘", "📁 网红库", "📥 批量导入", "⚙️ 筛选设置"
])

# ============================================================
# Tab 1.5: 贴链接邀约 —— 手动刷到的博主，贴主页链接直接入库 + 出邮件
# ============================================================

with tab_mail:
    st.markdown("### ✉️ 贴链接邀约 · 手动刷到的博主，贴主页就出邮件")
    st.markdown("不用先跑搜索挖掘：看到合适的频道把链接粘进来就行 —— 自动补全订阅/播放/邮箱/垂类 → 进网红库 → 直接出韩语邀约邮件。")
    st.markdown("")

    if not st.session_state.api_key:
        st.info("👈 请先在左侧填入 YouTube API Key（读频道信息要用）")
    else:
        st.caption("一个链接约消耗 3~4 次 YouTube 配额（读频道 + 上传列表 + 视频详情），日常贴几条完全够用。"
                   "库里已有的博主只会刷新数据，不会把「已引入 / 已合作」这类状态改回去。")
        with st.form("mi_form", clear_on_submit=True):
            _mi_txt = st.text_area(
                "博主主页链接（一行一个；也支持 @名字、视频链接、UC 开头的频道ID）",
                key="mi_raw", height=104,
                placeholder="https://www.youtube.com/@nailsora\n"
                            "https://www.youtube.com/watch?v=xxxxxxxxxxx\n"
                            "@dailyhome")
            _mi_go = st.form_submit_button("📧 识别 · 入库 · 出邮件", use_container_width=True)

        _mi_auto = None
        if _mi_go:
            # 表单是 clear_on_submit，提交这一帧拿返回值最稳，session_state 可能已被清空
            _mi_lines = [x.strip() for x in re.split(r"[\n,;，；]+", _mi_txt or st.session_state.get("mi_raw", "")) if x.strip()]
            if not _mi_lines:
                st.warning("先粘贴至少一个博主主页链接")
            else:
                _mi_out = [_manual_invite_fetch(x) + (x,) for x in _mi_lines]
                # 同一链接重复贴时，把上一次的邮件缓存清掉，免得看到旧数据写的草稿
                for _mi_k, _mi_r, _mi_m, _mi_l in _mi_out:
                    if _mi_r:
                        _mi_cid = _mi_r.get("channel_id", "")
                        st.session_state.pop(f"dlg_subj_{_mi_cid}", None)
                        st.session_state.pop(f"dlg_body_{_mi_cid}", None)
                st.session_state.mi_results = _mi_out
                _mi_ok = [r for r in _mi_out if r[0] != "bad"]
                if len(_mi_ok) == 1:
                    _mi_auto = _mi_ok[0]      # 只认出一个就直接弹窗，省一次点击
                elif not _mi_ok:
                    st.session_state.pop("mi_results", None)

        _mi_rows = st.session_state.get("mi_results") or []
        if _mi_rows:
            st.markdown("---")
            for _mi_i, (_mi_kind, _mi_rec, _mi_msg, _mi_ln) in enumerate(_mi_rows):
                if _mi_kind == "bad":
                    st.error(_mi_msg)
                    continue
                _mi_tag = {"new": st.success, "old": st.info, "nolib": st.warning}[_mi_kind]
                _mi_tag(_mi_msg)
                _mi_c1, _mi_c2 = st.columns([3, 1])
                with _mi_c1:
                    _mi_subs = _mi_rec.get("subscribers") or 0
                    try:
                        _mi_subs = f"{int(float(_mi_subs)):,}"
                    except (TypeError, ValueError):
                        _mi_subs = str(_mi_subs)
                    _mi_cat = _mi_rec.get("content_category") or _mi_rec.get("ai_content_category") or "未判定"
                    _mi_score = _mi_rec.get("score_total") or (_mi_rec.get("scores") or {}).get("total", 0)
                    _mi_name = str(_mi_rec.get("channel_name") or "未命名频道").replace("[", "［").replace("]", "］")
                    st.markdown(f"**{_mi_name}** · 订阅 {_mi_subs} · 内容垂类 {_mi_cat} · "
                                f"[打开主页]({_mi_rec.get('channel_url') or _mi_ln})")
                    _mi_mails = _norm_email_list(_mi_rec.get("emails"))
                    st.caption("邮箱：" + ("、".join(_mi_mails) if _mi_mails
                                          else "没抓到 → 弹窗里手动抄一个，点「💾 存档」写进档案")
                               + f" · 综合评分 {_mi_score}")
                with _mi_c2:
                    st.write("")
                    if st.button("📧 生成BD邮件", key=f"mi_mail_{_mi_i}", use_container_width=True):
                        bd_email_dialog(_mi_rec, in_lib=True)
            st.caption("邮件主题和正文里的活动名（알리 ○○ 큐레이션 스타）按这个博主的垂类自动取词；"
                       "要更贴人的版本，弹窗里点「✨ 一键AI定制」。")

        if _mi_auto:
            bd_email_dialog(_mi_auto[1], in_lib=True)

# ============================================================
# Tab 1: 搜索挖掘
# ============================================================

with tab_search:
    st.markdown("### 搜索活跃博主")
    st.markdown("自动过滤：不活跃 / 订阅不符 / 已在库")
    st.markdown("")

    if not st.session_state.api_key:
        st.info("👈 请先在左侧填入 YouTube API Key")
    else:
        # ---------- AI 生成关键词：给个垂类，AI 现写韩语搜索词 ----------
        st.markdown("✨ **AI 生成关键词** · 说出垂类，自动产出韩语搜索词")
        _gc1, _gc2 = st.columns([4, 1])
        with _gc1:
            _ai_vertical = st.text_input(
                "垂类", key="ai_vertical_input", label_visibility="collapsed",
                placeholder="例：家居收纳 / 美甲 / 露营装备",
            )
        with _gc2:
            _gen_btn = st.button("✨ 生成关键词", use_container_width=True)
        if _gen_btn:
            if not _ai_vertical.strip():
                st.warning("先输入一个想挖的垂类，比如：家居收纳")
            else:
                with st.spinner(f"🤖 AI 正在围绕「{_ai_vertical.strip()}」想搜索词…"):
                    _gen_kws, _gen_err = generate_keywords(_ai_vertical)
                if _gen_err:
                    st.error(f"😅 生成失败：{_gen_err}（下面预置关键词组照常可用）")
                else:
                    st.session_state.ai_kws = _gen_kws
                    st.session_state.ai_kws_for = _ai_vertical.strip()
        if st.session_state.get("ai_kws"):
            st.caption(f"🤖 根据「{st.session_state.get('ai_kws_for', '')}」生成 · 点任意一个直接搜索，⚡批量会挖这一组")
            for row_start in range(0, len(st.session_state.ai_kws), 3):
                chip_cols = st.columns(3)
                for j, kw in enumerate(st.session_state.ai_kws[row_start:row_start + 3]):
                    with chip_cols[j]:
                        if st.button(kw, key=f"aikw_{row_start + j}", use_container_width=True):
                            st.session_state.pending_kw = kw

        # ---------- 预置关键词组（折叠，保持页面简洁） ----------
        # 第二期起取消了"先选垂类"：点任意关键词直接搜，挖到的博主由 AI 自动判定垂类和相关度
        if "kw_group" not in st.session_state or st.session_state.kw_group not in KW_LIB:
            st.session_state.kw_group = next(iter(KW_LIB))
        with st.expander("📚 现成关键词组（6 组）", expanded=False):
            _group_names = list(KW_LIB.keys())
            with st.container():
                st.markdown('<div class="kwgroup-marker"></div>', unsafe_allow_html=True)
                _gcols = st.columns(len(_group_names))
                for _gi, _g in enumerate(_group_names):
                    with _gcols[_gi]:
                        if st.button(_g, key=f"kwgroup_{_g}", use_container_width=True,
                                     type="primary" if _g == st.session_state.kw_group else "secondary"):
                            st.session_state.kw_group = _g
            _sel_kws = KW_LIB[st.session_state.kw_group]
            st.caption(f"🗂 {st.session_state.kw_group} · 点任意一个直接搜索")
            for row_start in range(0, len(_sel_kws), 3):
                chip_cols = st.columns(3)
                for j, kw in enumerate(_sel_kws[row_start:row_start + 3]):
                    with chip_cols[j]:
                        if st.button(kw, key=f"kwchip_{st.session_state.kw_group}_{row_start + j}",
                                     use_container_width=True):
                            st.session_state.pending_kw = kw
        st.markdown("")

        # ---------- 搜索模式 + 关键词 ----------
        # 整块包进 st.form：打字、切换模式都只改浏览器里的草稿，
        # 必须点「搜索」或「批量」才提交 → 页面不再每敲一个字就重演一遍。
        if "search_order" not in st.session_state:
            st.session_state.search_order = "🎯 按相关性（更对口）"
        with st.form("search_form", clear_on_submit=False):
            order_choice = st.radio(
                "搜索模式",
                ["🕐 按时间（新视频优先）", "🎯 按相关性（更对口）"],
                index=0 if st.session_state.search_order.startswith("🕐") else 1,
                horizontal=True,
                key="search_mode_radio",
                help=f"按时间：搜最近 {st.session_state.config.get('window_days', 60)} 天的新视频，活跃小博主更容易被挖到；按相关性：搜最匹配的视频，内容更精准但大频道偏多。两种配额消耗相同。",
            )
            col1, col2, col3 = st.columns([3, 1, 1])
            with col1:
                keyword_input = st.text_input(
                    "搜索关键词", placeholder="自定义关键词，例：자취방 꾸미기",
                    label_visibility="collapsed", key="keyword_input",
                )
            with col2:
                search_btn = st.form_submit_button(
                    "🔍 搜索", use_container_width=True,
                    help="输入完点这里（或按回车）才开始搜；打字过程中页面不会再重演")
            with col3:
                batch_btn = st.form_submit_button(
                    "⚡ 批量", use_container_width=True,
                    help="有AI生成的关键词时，把生成的一组全挖一遍；没有则挖全部预置关键词（配额消耗大，建议配额充足时用）")
        st.session_state.search_order = order_choice
        search_order_api = "date" if order_choice.startswith("🕐") else "relevance"

        st.markdown("")

        # 获取库中记录用于去重（只拉去重必需的轻量字段，避免全表传输）
        db = get_db()
        if db:
            db_records, _dd_fail = _get_dedup_records(
                st.session_state.supabase_url, st.session_state.supabase_key,
                st.session_state.sb_token
            )
            if _dd_fail:
                _get_dedup_records.clear()   # 失败结果不能进缓存，下一次交互立刻重试
                st.warning("⚠️ 这次没读到网红库，下面卡片上的「已在库」标记可能不准；"
                           "重复入库不会写坏数据（会走更新），但看着会重复显示")
        else:
            db_records = st.session_state.local_db

        # 搜索触发：优先用点击的推荐词，其次用自定义输入
        search_keyword = None
        if st.session_state.get("pending_kw"):
            search_keyword = st.session_state.pop("pending_kw")
        elif search_btn and keyword_input.strip():
            search_keyword = keyword_input.strip()
        if search_keyword:
            # 记下来给「⚙️ 筛选设置」页试算：那个词按当前设置实际会扩成哪几个搜索词
            st.session_state["last_kw"] = search_keyword

        # 单个搜索
        if search_keyword:
            st.session_state.quota.last_error = ""
            st.session_state.pop("_search_interrupted", None)
            _status_box = st.empty()
            _status_box.info(f"🔍 正在搜索「{search_keyword}」…")
            # 边跑边记账：以前是"全跑完的最后一步才写结果"，中途被页面重演打断就一笔
            # 都没落下，人全丢。现在每验证通过一个就立刻进账本，打断也保得住。
            st.session_state.search_results = []
            _live = st.session_state.search_results

            def _live_add(_r, _book=_live):
                _book.append(_r)

            st.session_state._search_running = True
            try:
                results = search_and_verify(
                    keyword=search_keyword,
                    api_key=st.session_state.api_key,
                    quota=st.session_state.quota,
                    config=st.session_state.config,
                    db_records=db_records,
                    order=search_order_api,
                    status_cb=lambda m: _status_box.info(f"🔍 {m}"),
                    on_hit=_live_add,
                )
            except Exception as _e:
                if _is_streamlit_control(_e):
                    raise
                results = _live
                st.error(f"❌ 搜索中途出错（已经挖到的 {len(_live)} 人帮你保住了）："
                         f"{type(_e).__name__}: {_e}")
            # 第二期：挖完交给 AI 定垂类、打相关度、出标签，再按新权重重排
            _ai_note = _enrich_with_ai(results, _status_box) if results else ""
            st.session_state.search_results = results
            st.session_state._search_running = False
            st.session_state.search_log.append({
                "keyword": search_keyword,
                "time": datetime.now().strftime("%H:%M"), "results": len(results),
            })
            st.session_state.search_log = st.session_state.search_log[-10:]
            if results:
                _status_box.success(f"✅ 找到 {len(results)} 个符合条件的活跃博主")
                if _ai_note:
                    st.caption(f"🤖 {_ai_note}")
            else:
                _err = st.session_state.quota.last_error
                if _err:
                    _status_box.error(f"❌ {_err}")
                else:
                    _status_box.warning("未找到符合条件的博主（可能都已不活跃或已在库中）")

        # 批量搜索
        if batch_btn:
            if st.session_state.get("ai_kws"):
                keywords = list(st.session_state.ai_kws)
                _batch_desc = f"AI生成的 {len(keywords)} 个关键词（「{st.session_state.get('ai_kws_for', '')}」）"
            else:
                keywords = [kw for kws in KW_LIB.values() for kw in kws]
                _batch_desc = f"全部预置关键词 {len(keywords)} 个"
            errors_seen = []
            st.session_state.quota.last_error = ""
            st.session_state.pop("_search_interrupted", None)
            # 每个关键词的成本 = 搜索成本（翻页/Shorts/双排序）+ 验证缓冲（约50频道×3）
            per_kw_cost = estimate_search_cost(st.session_state.config) + 150
            progress = st.progress(0)
            status_text = st.empty()
            status_text.info(f"⚡ 开始批量挖掘：{_batch_desc}")

            # 边跑边记账：每挖到一个人立刻进结果账本（跨关键词自动去重）。
            # 中途被页面重演打断、或某个关键词报错，前面已经挖到的人都还在。
            st.session_state.search_results = []
            _blive = st.session_state.search_results
            _bseen = set()

            def _b_add(_r, _book=_blive, _ids=_bseen):
                _cid = _r.get("channel_id")
                if not _cid or _cid in _ids:
                    return
                _ids.add(_cid)
                _book.append(_r)

            st.session_state._search_running = True
            for i, kw in enumerate(keywords):
                if not st.session_state.quota.can_afford(per_kw_cost):
                    status_text.warning(f"⚠️ 配额不足，已完成 {i}/{len(keywords)}，剩余关键词先跳过")
                    break
                status_text.info(f"🔍 搜索中 ({i + 1}/{len(keywords)}): {kw} · 已找到 {len(_blive)} 人")
                try:
                    search_and_verify(
                        keyword=kw,
                        api_key=st.session_state.api_key,
                        quota=st.session_state.quota,
                        config=st.session_state.config,
                        db_records=db_records,
                        order=search_order_api,
                        status_cb=lambda m, _i=i, _kw=kw: status_text.info(
                            f"({_i + 1}/{len(keywords)} · {_kw}) {m}"),
                        on_hit=_b_add,
                    )
                except Exception as _e:
                    if _is_streamlit_control(_e):
                        raise
                    errors_seen.append(f"{kw}：{type(_e).__name__}")
                if st.session_state.quota.last_error:
                    if st.session_state.quota.last_error not in errors_seen:
                        errors_seen.append(st.session_state.quota.last_error)
                    st.session_state.quota.last_error = ""
                progress.progress((i + 1) / len(keywords))

            # 第二期：挖完统一交给 AI 分析并按新权重重排（就地改同一本账，
            # st.session_state.search_results 与 _blive 是同一个列表）
            _ai_note_batch = _enrich_with_ai(_blive, status_text) if _blive else ""
            st.session_state._search_running = False
            status_text.success(f"✅ 批量完成，共 {len(_blive)} 个活跃博主")
            if _ai_note_batch:
                st.caption(f"🤖 {_ai_note_batch}")
            if errors_seen:
                st.warning("⚠️ 部分关键词遇到问题：" + "；".join(errors_seen[:2]) +
                           "（其余关键词已正常完成）")

        # ---------- 搜索结果（和搜索同页展示） ----------
        _render_flash()
        _render_owner_warn()
        if st.session_state.search_results:
            st.markdown("---")
            st.markdown("### 🎯 搜索结果")

            results = st.session_state.search_results

            # 上一轮被掐断时给个明白话：人没丢，只是没跑完
            if st.session_state.pop("_search_interrupted", None):
                st.warning(
                    f"⚠️ 上一次搜索被中途打断了（你在它跑的时候又点了别的，或者网页跟服务器断了）。"
                    f"已经挖到的 **{len(results)}** 位都给你留着，不会丢；"
                    f"只是剩下的关键词没跑完、AI 垂类标签可能没刷齐。"
                    f"想接着挖：直接点「⚡ 批量」补剩下的，或者换个关键词再搜。")

            # 筛选（包进表单：拖动滑块/切换排序不刷新整页，点「应用筛选」才生效）
            if "res_min_score" not in st.session_state:
                st.session_state.res_min_score = st.session_state.config.get("score_threshold", 45)
            if "res_sort" not in st.session_state:
                st.session_state.res_sort = "综合评分"
            with st.form("res_filter_form", clear_on_submit=False):
                col_f1, col_f2, col_f3 = st.columns([2, 2, 1])
                with col_f1:
                    _f_score = st.slider("最低评分", 0, 100,
                                         st.session_state.res_min_score, step=5)
                with col_f2:
                    _f_sort_opts = ["综合评分", "订阅量", "近10条均播", "长视频均播", "短视频均播", "最近更新"]
                    _f_sort = st.selectbox("排序", _f_sort_opts,
                                           index=_f_sort_opts.index(st.session_state.res_sort)
                                           if st.session_state.res_sort in _f_sort_opts else 0)
                with col_f3:
                    _f_apply = st.form_submit_button("应用筛选", use_container_width=True)
                if _f_apply:
                    st.session_state.res_min_score = _f_score
                    st.session_state.res_sort = _f_sort
            min_score_filter = st.session_state.res_min_score
            sort_by = st.session_state.res_sort

            ai_gate = int(st.session_state.config.get("ai_min_relevance", 40))
            filtered, pending = split_main_pending(results, min_score_filter, ai_gate)
            sort_keys = {
                "综合评分": lambda x: x["scores"]["total"],
                "订阅量": lambda x: x["subscribers"],
                "近10条均播": lambda x: x["avg_views_30d"],
                "长视频均播": lambda x: x.get("avg_views_long", 0),
                "短视频均播": lambda x: x.get("avg_views_short", 0),
                "最近更新": lambda x: x["last_upload"],
            }
            filtered.sort(key=sort_keys[sort_by], reverse=True)

            if pending:
                st.markdown(f"共 {len(filtered)} 个博主 · 另有 {len(pending)} 个（评分未过线或AI相关度偏低），收在下方待定区")
            else:
                st.markdown(f"共 {len(filtered)} 个博主")
            st.markdown("")

            # 频道卡片（主列表）
            for idx, ch in enumerate(filtered):
                _render_result_card(ch, idx + 1, "m")

            # 待定区：未达最低评分、或 AI 相关度偏低的博主，默认折叠，留给人工翻看
            if pending:
                with st.expander(f"🕵️ 待定区 · {len(pending)} 个待人工翻看（评分未过线或AI相关度<{ai_gate}，不直接丢弃）"):
                    st.caption("这些博主没过线上的标准，但可能值得看一眼——看中了直接点「加入网红库」。")
                    pending.sort(key=lambda x: x["scores"]["total"], reverse=True)
                    for pi, ch in enumerate(pending):
                        _render_result_card(ch, pi + 1, "p")

            # 批量操作
            st.markdown("---")
            col_ba1, col_ba2 = st.columns(2)
            with col_ba1:
                if st.button("✅ 全部加入网红库", use_container_width=True):
                    db = get_db()
                    added = 0
                    re_marked = 0
                    for ch in filtered:
                        if db:
                            if db.exists(ch["channel_id"]):
                                # 已在库中：重置为「新发现」（不能重复插入）
                                if db.update_status(ch["channel_id"], "新发现"):
                                    re_marked += 1
                            elif db.add_influencer(ch, st.session_state.user_name):
                                added += 1
                        else:
                            _hit = [lr for lr in st.session_state.local_db if lr.get("channel_id") == ch["channel_id"]]
                            if _hit:
                                _apply_status_date(_hit[0], "新发现")
                                re_marked += 1
                            else:
                                ch["status"] = "新发现"
                                ch["status_date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
                                ch["discovered_by"] = st.session_state.user_name
                                st.session_state.local_db.append(ch)
                                added += 1
                    _invalidate_lib_caches()
                    _msg = f"已添加 {added} 个博主，均标记为「新发现」"
                    if re_marked:
                        _msg += f"；另有 {re_marked} 个已在库中，已重新标记为「新发现」"
                    st.success(_msg)
            with col_ba2:
                if filtered:
                    export_data = []
                    for ch in filtered:
                        export_data.append({
                            "频道名": ch["channel_name"], "主页链接": ch["channel_url"],
                            "内容垂类(拍什么)": ch.get("ai_content_category", "") or ch.get("content_category", ""),
                            "可带货垂类(AI判定)": _cat_export_label(ch.get("category", "")),
                            "AI相关度": ch.get("ai_relevance", "") if ch.get("ai_analyzed") else "",
                            "AI标签": " / ".join(ch.get("ai_tags", [])),
                            "订阅量": ch["subscribers"],
                            "近10条均播": ch["avg_views_30d"],
                            "长视频均播": ch.get("avg_views_long", 0),
                            "短视频均播": ch.get("avg_views_short", 0),
                            "近10条短视频数": ch.get("shorts_count", 0),
                            "评分": ch["scores"]["total"],
                            "联系邮箱": ", ".join(ch.get("emails", [])) or "未公开",
                            "有商业合作": "是" if ch.get("commercial_history", {}).get("has_commercial") else "否",
                            "最近更新": ch["last_upload"],
                            "代表视频": " / ".join(ch.get("recent_titles", [])[:3]),
                        })
                    buffer = BytesIO()
                    _xlsx_df(export_data).to_excel(buffer, index=False, engine="openpyxl")
                    st.download_button(
                        "📥 导出结果 (Excel)", data=buffer.getvalue(),
                        file_name=f"搜索结果_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        use_container_width=True,
                    )
        elif not st.session_state.search_log:
            st.info("💡 点上方关键词，或输入后点「搜索」")

        # 搜索历史
        if st.session_state.search_log:
            st.markdown("")
            st.markdown("#### 📜 最近搜索")
            for log in reversed(st.session_state.search_log[-8:]):
                st.caption(f"{log['time']} · {log['keyword']} · {log['results']}个结果")


# ============================================================
# Tab 2: 网红库
# ============================================================

@st.fragment
def _library_fragment():
    st.markdown("### 网红库")
    st.markdown("")

    # 状态变更的成功提示统一在这里显示（操作时先写入 session，rerun 后弹出，避免提示消失）
    _chg_msg = st.session_state.pop("_status_change_msg", None)
    if _chg_msg:
        if _chg_msg.startswith("✅"):
            st.success(_chg_msg)
        else:
            st.warning(_chg_msg)
    # 批量刷新/批量删除的结果也走同一套：直接 st.success 再 st.rerun 会被这次重跑吃掉
    _render_flash("libfrag")
    _render_owner_warn()

    db = get_db()

    # ---- YTS 履约自动同步：每次打开网红库悄悄对一遍（5 分钟冷却，防频繁调用）----
    if db:
        import time as _time
        try:
            import yts_sync as _yts
        except Exception:
            _yts = None
            if not st.session_state.get("_yts_import_hinted"):
                st.session_state["_yts_import_hinted"] = True
                st.session_state["_yts_sync_msg"] = "🔗 YTS 同步模块加载失败（可能缺依赖），不影响正常使用"
        if _yts is not None and _time.time() - st.session_state.get("_yts_sync_ts", 0) > 300:
            st.session_state["_yts_sync_ts"] = _time.time()
            _summary = None
            try:
                if _yts.yts_available():
                    with st.spinner("正在同步 YTS 履约状态…"):
                        _summary = _yts.run_sync(db)
                elif not st.session_state.get("_yts_nokey_hinted"):
                    st.session_state["_yts_nokey_hinted"] = True
                    st.session_state["_yts_sync_msg"] = "🔗 YTS 同步未接通（未配置宜搭钥匙），两边暂不自动对齐"
            except Exception:
                if not st.session_state.get("_yts_err_hinted"):
                    st.session_state["_yts_err_hinted"] = True
                    st.session_state["_yts_sync_msg"] = "🔗 YTS 这次没同步成功（网络或宜搭波动），不影响正常使用"
            if _summary and _summary.get("error"):
                # 出错原因在 run_sync 返回值里（以前这里读的是一个从来不存在的 "failed" 键，等于没接）
                st.session_state["_yts_sync_msg"] = f"🔗 YTS 这轮没同步：{_summary['error']}"
            elif _summary:
                _marked = int(_summary.get("marked") or 0)
                _created = int(_summary.get("created") or 0)
                _terminated = int(_summary.get("terminated") or 0)
                _reverted = int(_summary.get("reverted") or 0)
                _recruited = int(_summary.get("recruited") or 0)
                _skipped = int(_summary.get("skipped") or 0)
                _ignored = int(_summary.get("ignored") or 0)
                if _marked or _created or _terminated or _reverted or _recruited \
                        or _skipped or _ignored:
                    st.session_state["_yts_dbfail_hinted"] = False
                    _invalidate_lib_caches()
                    _bits = []
                    if _marked:
                        _bits.append(f"{_marked} 人标为已引入")
                    if _created:
                        _bits.append(f"{_created} 人从 YTS 补建入库")
                    if _terminated:
                        _bits.append(f"{_terminated} 人 YTS 退出履约，已退回「已发邮件」")
                    if _recruited:
                        _bits.append(f"{_recruited} 人挖掘归属按 YTS 更新")
                    if _skipped:
                        _bits.append(f"{_skipped} 人本轮跳过未改")
                    if _ignored:
                        _bits.append(f"{_ignored} 人有拒绝/淘汰结论，保持不动")
                    st.session_state["_yts_sync_msg"] = "🔗 YTS 履约已同步：" + " · ".join(_bits)
                    st.rerun()

    # 同步结果在这里显示（上面只写进 session，不弹出来等于没告诉用户）
    _sync_msg = st.session_state.pop("_yts_sync_msg", None)
    if _sync_msg:
        st.info(_sync_msg)

    user_name = st.session_state.user_name or ""

    # 初始化筛选/分页状态
    _db_defaults = {
        "filter_status": "全部",
        "filter_cat": [],
        "filter_ccat": [],
        "filter_q": "",
        "filter_discoverer": "全部",
        "db_sort": "添加时间",
        "db_page": 1,
        "db_page_size": 30,
    }
    for k, v in _db_defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

    # view_mode 优先用个人配置，默认列表模式
    if "view_mode" not in st.session_state:
        st.session_state.view_mode = st.session_state.config.get("view_mode", "list")

    def _reset_db_page():
        st.session_state.db_page = 1

    def _flush_note(cid: str) -> bool:
        """把某个网红的备注真正写库（带并发判定）。返回是否写入成功。"""
        val = st.session_state.get(f"nt_{cid}", "")
        _db = get_db()
        ok = True
        if _db:
            # 写入前现读最新备注做并发判定：和渲染时的底稿、本次要存的值都不同，
            # 说明编辑期间被别人改过——仍按本人版本保存，但提示一下
            latest = _db.get_record(cid)
            base = st.session_state.get(f"ntbase_{cid}")
            conflict = latest is not None and (latest.get("notes") or "") not in (base, val)
            ok = _db.update_notes(cid, val)
            if not ok:
                st.session_state["_status_change_msg"] = "⚠️ 备注没存上：这个网红可能已被队友删除"
            elif conflict:
                st.session_state["_status_change_msg"] = "⚠️ 备注在你编辑期间被其他人修改过，已按你的版本保存"
        else:
            for lr in st.session_state.local_db:
                if lr.get("channel_id") == cid:
                    lr["notes"] = val
        st.session_state[f"ntbase_{cid}"] = val
        st.session_state.pop(f"_note_dirty_{cid}", None)
        _invalidate_lib_caches()
        return ok

    def _note_keystroke(cid: str):
        """备注框 on_change：只记一下「刚敲过字」，不写库。
        （旧版每敲一个字就写一次库+打穿全队缓存，打20个字=20趟数据库）"""
        st.session_state[f"_note_dirty_{cid}"] = time.time()

    _flushed_any = False
    for _k in [k for k in st.session_state.keys() if k.startswith("_note_dirty_")]:
        _cid_dirty = _k[len("_note_dirty_"):]
        # 停手超过 1 秒才真正保存；还在打字就继续攒着
        if time.time() - st.session_state.get(_k, 0) >= 1.0:
            _flush_note(_cid_dirty)
            _flushed_any = True
    if _flushed_any:
        # 不 rerun：本轮后面的查询会自然拿到最新备注；提示当场弹出
        _note_msg = st.session_state.pop("_status_change_msg", None)
        if _note_msg:
            if _note_msg.startswith("✅"):
                st.success(_note_msg)
            else:
                st.warning(_note_msg)

    # 挖掘人选项（用成员表，避免全量扫 influencers）
    if db:
        discoverer_options = ["全部", "只看我的"] + db.get_members()
    else:
        discoverer_options = ["全部", "只看我的"] + sorted({
            r.get("discovered_by", "") for r in st.session_state.local_db if r.get("discovered_by")
        })

    # 统计（一次请求统计全部状态，不走全量拉取）
    _counts_failed = False
    if db:
        status_counts, _counts_failed = _count_all_statuses(
            st.session_state.supabase_url, st.session_state.supabase_key,
            st.session_state.sb_token,
        )
        if _counts_failed:
            # 失败的那次结果必须踢出缓存，否则恢复之前会一直显示"没连上"（ttl 180s）
            _count_all_statuses.clear()
        total_count = status_counts.get("total", 0)
        if _counts_failed and st.session_state.get("_lib_last_counts"):
            # 数据库抖动：不能把「查失败」当「库是空的」，退回上次成功的统计
            status_counts = st.session_state["_lib_last_counts"]
            total_count = status_counts.get("total", 0)
        elif not _counts_failed:
            st.session_state["_lib_last_counts"] = status_counts
    else:
        all_local = st.session_state.local_db
        total_count = len(all_local)
        status_counts = {"total": total_count}
        for r in all_local:
            s = r.get("status", "") or "新发现"
            status_counts[s] = status_counts.get(s, 0) + 1

    if total_count == 0 and not _counts_failed:
        st.info("网红库为空。搜索后点击「加入网红库」，或使用「📥 批量导入」添加已有合作博主。")
    elif total_count == 0:
        st.error("⚠️ 这次没连上数据库。库不一定是空的，请稍后再打开看看。")
    else:
        if _counts_failed:
            st.warning("⚠️ 数据库连接不稳，正在显示最近一次成功加载的数据，稍后再试")
        cols = st.columns(4)
        labels = ["总数", "新发现", "已发邮件", "已引入"]
        keys = ["total", "新发现", "已发邮件", "已引入"]
        for col, label, key in zip(cols, labels, keys):
            with col:
                st.metric(label, status_counts.get(key, 0))

        st.markdown("")

        # 筛选
        col_f0, col_f1, col_f2, col_f3, col_f4, col_f5 = st.columns(
            [1.2, 0.9, 1.1, 1.1, 0.9, 0.8])
        with col_f0:
            st.text_input(
                "搜索", key="filter_q", on_change=_reset_db_page,
                placeholder="🔍 昵称 / 频道ID",
                help="按频道昵称或频道ID模糊搜索",
            )
        with col_f1:
            st.selectbox(
                "状态", ["全部", "新发现", "已发邮件", "已引入", "已拒绝", "已淘汰"],
                key="filter_status", on_change=_reset_db_page,
            )
        with col_f2:
            st.multiselect(
                "内容垂类(拍什么)", options=CONTENT_CATEGORY_TABLE, placeholder="全部内容垂类",
                help="频道在拍什么内容（AI判定的17类）。老博主没跑过新版AI的暂时为空",
                key="filter_ccat", on_change=_reset_db_page,
            )
        with col_f3:
            st.multiselect(
                "带货垂类(卖什么)", options=AI_CATEGORY_TABLE + list(KW_LIB.keys()),
                placeholder="全部带货垂类",
                help="适合挂哪类商品链接（速卖通官方类目）。新博主由AI判定，老博主是原来的中文垂类",
                key="filter_cat", on_change=_reset_db_page,
            )
        with col_f4:
            st.selectbox(
                "👤 挖掘人", discoverer_options,
                help="「只看我的」= 只显示你挖的博主；也可以选同事名字看 TA 挖了谁",
                key="filter_discoverer", on_change=_reset_db_page,
            )
        with col_f5:
            st.selectbox(
                "排序", ["添加时间", "状态变更时间", "评分", "订阅量", "最近更新"],
                key="db_sort", on_change=_reset_db_page,
                help="「状态变更时间」= 最后一次改状态（入库/发邮件/引入/淘汰）的时间，"
                     "刚操作过的人排最前；「添加时间」只认首次入库那天",
            )

        # 当前筛选条件
        status = st.session_state.filter_status
        category = tuple(st.session_state.filter_cat) if st.session_state.filter_cat else tuple()
        content_category = tuple(st.session_state.filter_ccat) if st.session_state.filter_ccat else tuple()
        discoverer = st.session_state.filter_discoverer
        # 搜索防抖：敲字过程中沿用上一次搜索词（命中页面缓存，零数据库请求），
        # 停手约 0.6 秒才真正查一次。旧版每敲一个字打两次数据库。
        _q_now = (st.session_state.filter_q or "").strip()
        if _q_now != st.session_state.get("_q_prev_render", _q_now):
            st.session_state["_q_keystroke_at"] = time.time()  # 这次 rerun 是敲字触发
        st.session_state["_q_prev_render"] = _q_now
        if _q_now != st.session_state.get("_q_applied", _q_now) \
                and time.time() - st.session_state.get("_q_keystroke_at", 0) < 0.6:
            time.sleep(0.35)  # fragment 内小睡等后续输入；片段重跑，不影响别的页面
            st.rerun()
        st.session_state["_q_applied"] = _q_now
        name_q = _q_now
        sort_by = st.session_state.db_sort
        page_size = st.session_state.db_page_size
        page = st.session_state.db_page

        # 获取分页记录
        _page_failed = False
        if db:
            filtered_count, _cnt_fail = _count_records(
                st.session_state.supabase_url, st.session_state.supabase_key,
                st.session_state.sb_token,
                status, category, content_category, discoverer, user_name,
                name_q,
            )
            total_pages = max(1, (filtered_count + page_size - 1) // page_size)
            if page > total_pages:
                st.session_state.db_page = total_pages
            page = max(1, min(page, total_pages))
            records_page, _pg_fail = _get_paginated_records(
                st.session_state.supabase_url, st.session_state.supabase_key,
                st.session_state.sb_token,
                page, page_size, status, category, content_category,
                discoverer, user_name, sort_by, True, name_q,
            )
            _page_failed = _cnt_fail or _pg_fail
            if _cnt_fail:
                _count_records.clear()          # 失败结果不能进缓存（函数体内 clear 无效）
            if _pg_fail:
                _get_paginated_records.clear()
            if not _page_failed:
                st.session_state["_lib_last_page"] = {
                    "records": records_page, "count": filtered_count}
            elif st.session_state.get("_lib_last_page"):
                # 数据库抖动：退回上次成功加载的一页，不给大家看空白/假空库
                _lp = st.session_state["_lib_last_page"]
                records_page, filtered_count = _lp["records"], _lp["count"]
                total_pages = max(1, (filtered_count + page_size - 1) // page_size)
        else:
            sort_map = {
                "添加时间": lambda x: x.get("added_date", ""),
                "状态变更时间": lambda x: x.get("status_date", ""),
                "评分": lambda x: x.get("score_total", 0) if isinstance(x.get("score_total"), (int, float)) else 0,
                "订阅量": lambda x: x.get("subscribers", 0),
                "最近更新": lambda x: x.get("last_upload", ""),
            }
            local = st.session_state.local_db[:]
            if name_q:
                kw = name_q.lower()
                local = [r for r in local if kw in (r.get("channel_name") or "").lower()
                         or kw in (r.get("channel_id") or "").lower()]
            if status != "全部":
                local = [r for r in local if r.get("status") == status]
            if st.session_state.filter_cat:
                local = [r for r in local if r.get("category") in st.session_state.filter_cat]
            if st.session_state.filter_ccat:
                local = [r for r in local if r.get("content_category") in st.session_state.filter_ccat]
            if discoverer == "只看我的":
                local = [r for r in local if r.get("discovered_by") == user_name]
            elif discoverer != "全部":
                local = [r for r in local if r.get("discovered_by") == discoverer]
            local.sort(key=sort_map[sort_by], reverse=True)
            filtered_count = len(local)
            total_pages = max(1, (filtered_count + page_size - 1) // page_size)
            if page > total_pages:
                st.session_state.db_page = total_pages
            page = max(1, min(page, total_pages))
            start = (page - 1) * page_size
            records_page = local[start:start + page_size]

        # 数据库抖动提示（统计正常、列表查询失败时补一条）
        if _page_failed and not _counts_failed:
            st.warning("⚠️ 数据库连接不稳，列表显示的是最近一次成功加载的数据，稍后再试")

        # 显示模式切换
        _vm_saved = st.session_state.view_mode
        col_vm, col_cnt = st.columns([4, 2])
        with col_vm:
            view_mode_label = st.radio(
                "显示模式", ["🗂 卡片模式", "📋 列表模式"],
                horizontal=True,
                index=0 if _vm_saved == "card" else 1,
                key="db_view_radio",
                label_visibility="collapsed",
                help="卡片模式适合逐个看详情；列表模式适合快速扫全库、批量改状态",
            )
        with col_cnt:
            st.markdown(f"显示 {filtered_count} / {total_count} 条 · 第 {page} / {total_pages} 页")
        view_mode = "card" if view_mode_label == "🗂 卡片模式" else "list"
        if view_mode != _vm_saved:
            st.session_state.view_mode = view_mode
            st.session_state.config["view_mode"] = view_mode
            _db_vm = get_db()
            if _db_vm and user_name:
                _db_vm.save_user_settings(user_name, st.session_state.config)
        st.markdown("")

        # 分页控件
        p_col1, p_col2, p_col3, p_col4 = st.columns([1, 1, 2, 1])
        with p_col1:
            def _prev_page():
                st.session_state.db_page = max(1, st.session_state.db_page - 1)
            st.button("◀ 上一页", disabled=(page <= 1), on_click=_prev_page, key="db_prev_page", use_container_width=True)
        with p_col2:
            def _next_page():
                st.session_state.db_page = min(total_pages, st.session_state.db_page + 1)
            st.button("下一页 ▶", disabled=(page >= total_pages), on_click=_next_page, key="db_next_page", use_container_width=True)
        with p_col3:
            st.markdown(
                f"<div style='text-align:center; padding-top:8px; font-weight:700;'>第 {page} / {total_pages} 页</div>",
                unsafe_allow_html=True,
            )
        with p_col4:
            st.selectbox(
                "每页条数", [20, 30, 50],
                key="db_page_size", on_change=_reset_db_page, label_visibility="collapsed",
            )

        # ---------- 批量操作工具条 ----------
        _init_batch_state()
        _batch_sel = st.session_state.batch_selected

        col_sa, col_info, col_sp = st.columns([1.2, 2, 3])
        with col_sa:
            if st.button("☑ 全选当前页", key="batch_select_all", use_container_width=True):
                for r in records_page:
                    cid = r.get("channel_id", "")
                    if cid:
                        st.session_state.batch_selected.add(cid)
                        st.session_state[f"bchk_{cid}"] = True
                st.rerun()
        with col_info:
            if _batch_sel:
                st.markdown(f"已选 **{len(_batch_sel)}** 人")
                if st.button("❎ 取消选择", key="batch_clear"):
                    _clear_batch_selection()
                    st.rerun()

        # 选中后显示批量操作按钮
        if _batch_sel:
            st.markdown("")
            bc1, bc2, bc3, bc4, bc5, bc6 = st.columns([1.8, 1.2, 1.2, 1.2, 1.2, 1.4])
            with bc1:
                batch_new_status = st.selectbox(
                    "目标状态", ["已发邮件", "新发现", "已引入", "已拒绝", "已淘汰"],
                    key="batch_status_select", label_visibility="collapsed",
                )
            with bc2:
                do_batch_status = st.button("✏️ 批量改状态", key="batch_do_status", use_container_width=True)
            with bc3:
                do_batch_refresh = st.button("🔄 刷新选中", key="batch_do_refresh", use_container_width=True)
            with bc4:
                do_batch_delete = st.button("🗑 批量删除", key="batch_do_delete", use_container_width=True)
            with bc5:
                do_batch_export = st.button("📥 导出选中", key="batch_do_export", use_container_width=True)
            with bc6:
                do_batch_transfer = st.button("👤 转移挖掘人", key="batch_do_transfer", use_container_width=True,
                                              help="把选中的博主转交给其他人负责（换负责人时用）")

            # 批量改状态（已拒绝/已淘汰必须填原因并二次确认，其余状态立即生效）
            def _batch_apply(new_status: str, reason: str = ""):
                _db_b = get_db()
                cids = list(_batch_sel)
                reason = reason.strip()
                if _db_b:
                    n = _db_b.batch_update_status(cids, new_status)
                    if reason:
                        for cid in cids:
                            # 备注是覆盖式写入，现读库里最新那行（和单条改状态同一口径），
                            # 不能用全表缓存，否则会盖掉队友刚写的备注
                            latest = _db_b.get_record(cid)
                            old = (latest.get("notes") or "") if latest else ""
                            _db_b.update_notes(cid, _append_reason(old, new_status, reason))
                    # Phase 2：批量标「已发邮件」= 本人对外触达，归属覆盖成当前登录人
                    if new_status == "已发邮件":
                        _who_b = (st.session_state.get("user_name") or "").strip()
                        if _who_b:
                            _lost_b = sum(1 for cid in cids
                                          if not _stamp_owner(_db_b, cid, _who_b))
                            if _lost_b:
                                _owner_warn(f"{_lost_b} 人的状态改成了「已发邮件」，"
                                            f"但归属没盖上「{_who_b}」（记录可能已被队友删除）")
                else:
                    for lr in st.session_state.local_db:
                        if lr.get("channel_id") in _batch_sel:
                            _apply_status_date(lr, new_status)
                            if reason:
                                lr["notes"] = _append_reason(lr.get("notes", "") or "", new_status, reason)
                    n = len(cids)
                # 同步行内下拉的组件状态，避免刷新后显示旧值
                for cid in cids:
                    st.session_state[f"lst_{cid}"] = new_status
                    st.session_state[f"st_{cid}"] = new_status
                _invalidate_lib_caches()
                _clear_batch_selection()
                st.session_state.pop("_batch_reason_needed", None)
                suffix = "，原因已记入备注" if reason else ""
                _missing = len(cids) - n
                if _missing > 0:
                    suffix += f"；另有 {_missing} 人没改成（可能已被队友删除）"
                st.session_state["_status_change_msg"] = f"✅ 已将 {n} 人状态改为「{new_status}」{suffix}"
                st.rerun()

            if do_batch_status:
                if batch_new_status in ("已拒绝", "已淘汰"):
                    st.session_state["_batch_reason_needed"] = True
                else:
                    _batch_apply(batch_new_status)

            if st.session_state.get("_batch_reason_needed"):
                if batch_new_status not in ("已拒绝", "已淘汰"):
                    # 目标状态换成了不需要原因的，自动退出填原因状态
                    st.session_state.pop("_batch_reason_needed", None)
                else:
                    st.warning(f"✍️ 将 {len(_batch_sel)} 人标为「{batch_new_status}」需要填写原因（会记入备注，方便以后复盘）")
                    _batch_reason = st.text_input(
                        "原因（必填）", key="batch_reason_input",
                        placeholder="例：内容不垂直 / 要价太高 / 长期不回复…",
                    )
                    brc1, brc2, _ = st.columns([1, 1, 4])
                    with brc1:
                        if st.button("✅ 确认修改", key="batch_reason_ok", use_container_width=True):
                            if _batch_reason.strip():
                                _batch_apply(batch_new_status, _batch_reason)
                            else:
                                st.session_state["_batch_reason_err"] = True
                    with brc2:
                        if st.button("取消", key="batch_reason_cancel", use_container_width=True):
                            st.session_state.pop("_batch_reason_needed", None)
                            st.rerun()
                    if st.session_state.pop("_batch_reason_err", False):
                        st.warning("⚠️ 请先填写原因再确认")

            # 批量刷新数据（只能刷新自己挖掘的）
            if do_batch_refresh:
                if not st.session_state.get("api_key"):
                    st.error("需要 API Key，请先在左侧填入后再刷新")
                else:
                    user_name = st.session_state.get("user_name", "")
                    all_recs, _rf_fail = get_all_records_safe()
                    if _rf_fail:
                        # 读失败会让 sel_map 变空，所有人都会被当成"非自己挖掘"跳过 —— 那是假结论。
                        # 不清空勾选，让用户看到提示后直接再点一次
                        st.session_state["_status_change_msg"] = (
                            "⚠️ 批量刷新已中止：这次没读到库（数据库或网络抖动），稍等片刻再点一次即可")
                        st.rerun()
                    sel_map = {r.get("channel_id", ""): r for r in all_recs if r.get("channel_id") in _batch_sel}
                    own_cids = []
                    skipped_names = []
                    for cid in _batch_sel:
                        rec = sel_map.get(cid, {})
                        if rec.get("discovered_by") == user_name:
                            own_cids.append(cid)
                        else:
                            skipped_names.append(rec.get("channel_name", cid))

                    refreshed = 0
                    failed_names = []
                    if own_cids:
                        progress = st.progress(0, text="准备刷新...")
                        for i, cid in enumerate(own_cids):
                            rec = sel_map[cid]
                            cn = rec.get("channel_name", cid)
                            progress.progress((i + 1) / len(own_cids), text=f"刷新 {cn} ...")
                            ok, msg = _refresh_one_channel(
                                cid, rec.get("channel_name", ""), rec.get("category", ""), owner=user_name
                            )
                            if ok and "✅" in msg:
                                refreshed += 1
                            else:
                                failed_names.append(f"{rec.get('channel_name', cid)}")
                        progress.empty()

                    _clear_batch_selection()
                    summary = f"✅ 成功刷新 {refreshed} 人"
                    if skipped_names:
                        summary += f"，跳过 {len(skipped_names)} 人（非自己挖掘）"
                    if failed_names:
                        summary += f"，失败 {len(failed_names)} 人"
                    _flash(summary, "success", "libfrag")
                    if failed_names:
                        _flash("刷新失败名单：" + "、".join(failed_names[:5]),
                               "error", "libfrag")
                    st.rerun()

            # 批量删除（二次确认）
            if do_batch_delete:
                st.session_state["_batch_delete_confirm"] = True
            if st.session_state.get("_batch_delete_confirm"):
                st.warning(f"⚠️ 确定要删除选中的 {len(_batch_sel)} 人吗？将从网红库隐藏（软删除），重新导入可恢复。")
                dc1, dc2, _ = st.columns([1, 1, 4])
                with dc1:
                    if st.button("确定删除", key="batch_confirm_del"):
                        _db_b = get_db()
                        cids = list(_batch_sel)
                        if _db_b:
                            n = _db_b.batch_remove(cids)
                        else:
                            st.session_state.local_db = [r for r in st.session_state.local_db if r.get("channel_id") not in _batch_sel]
                            n = len(cids)
                        _invalidate_lib_caches()
                        _clear_batch_selection()
                        st.session_state.pop("_batch_delete_confirm", None)
                        if n:
                            _flash(f"🗑 已删除 {n} 人" +
                                   (f"，另有 {len(cids) - n} 人没删掉（可能已被队友移除）"
                                    if n < len(cids) else ""),
                                   "success" if n == len(cids) else "warning", "libfrag")
                        else:
                            _flash("⚠️ 一个都没删掉：网络或权限问题，刷新页面后重试",
                                   "error", "libfrag")
                        st.rerun()
                with dc2:
                    if st.button("取消", key="batch_cancel_del"):
                        st.session_state.pop("_batch_delete_confirm", None)
                        st.rerun()

            # 批量转移挖掘人（换负责人：选目标人 → 二次确认 → 批量转）
            if do_batch_transfer:
                st.session_state["_batch_transfer_open"] = True
            if st.session_state.get("_batch_transfer_open"):
                st.info(f"👤 将选中的 {len(_batch_sel)} 人转交给新负责人（转移后，刷新权限、"
                        "「只看我的」筛选都跟着新负责人走）")
                _tf_members = db.get_members() if db else sorted({
                    r.get("discovered_by", "") for r in st.session_state.local_db
                    if r.get("discovered_by")})
                tc1, tc2, tc3 = st.columns([2, 1, 1])
                with tc1:
                    tf_target = st.selectbox(
                        "新的负责人", _tf_members or [user_name],
                        key="batch_transfer_target", label_visibility="collapsed",
                        placeholder="选择要转交给谁",
                    )
                with tc2:
                    if st.button("✅ 确认转移", key="batch_transfer_ok", type="primary",
                                 use_container_width=True):
                        if not tf_target:
                            st.warning("请先选择新的负责人")
                        else:
                            _db_t = get_db()
                            _cids_t = list(_batch_sel)
                            _collabs_note = ""
                            if _db_t:
                                _n_t = _db_t.batch_update_discoverer(_cids_t, tf_target)
                                # YTS 归属以合作表为准，不跟着改的话下一轮同步会把人转回去
                                _nc = _db_t.sync_collabs_recruiters(_cids_t, tf_target)
                                if _nc is None:
                                    _collabs_note = ("；⚠️ YTS 合作表没同步上，"
                                                     "下次打开网红库归属可能被改回去，请稍后再转一次")
                            else:
                                for _lr in st.session_state.local_db:
                                    if _lr.get("channel_id") in _batch_sel:
                                        _lr["discovered_by"] = tf_target
                                _n_t = len(_cids_t)
                            _invalidate_lib_caches()
                            _clear_batch_selection()
                            st.session_state.pop("_batch_transfer_open", None)
                            _missing_t = len(_cids_t) - _n_t
                            _msg_t = f"✅ 已将 {_n_t} 人转交给「{tf_target}」" + _collabs_note
                            if _missing_t > 0:
                                _msg_t += f"；另有 {_missing_t} 人没转成（可能已被队友删除）"
                            st.session_state["_status_change_msg"] = _msg_t
                            st.rerun()
                with tc3:
                    if st.button("取消", key="batch_transfer_cancel", use_container_width=True):
                        st.session_state.pop("_batch_transfer_open", None)
                        st.rerun()

            # 导出选中
            if do_batch_export:
                all_recs, _bx_fail = get_all_records_safe()
                if _bx_fail:
                    # 读失败时 all_recs 是空表，不能报"选中的网红不在记录中"——那是数据没丢却被说成丢了
                    st.error("这次没读到库（数据库或网络抖动），导出已中止。人还在库里，稍等再点一次即可")
                    all_recs = []
                sel_rows = []
                for r in all_recs:
                    if r.get("channel_id") in _batch_sel:
                        sel_rows.append({
                            "频道名": r.get("channel_name", ""), "链接": r.get("channel_url", ""),
                            "内容垂类": r.get("content_category", ""),
                            "可带货垂类": _cat_export_label(r.get("category", "")), "订阅量": r.get("subscribers", 0),
                            "评分": r.get("score_total", ""), "状态": r.get("status", ""),
                            "邮箱": r.get("emails", ""), "挖掘人": r.get("discovered_by", ""),
                            "备注": r.get("notes", ""), "添加日期": r.get("added_date", ""),
                        })
                if sel_rows:
                    buf = BytesIO()
                    _xlsx_df(sel_rows).to_excel(buf, index=False, engine="openpyxl")
                    st.download_button(
                        "⬇️ 点击下载选中网红 Excel", data=buf.getvalue(),
                        file_name=f"网红库_选中{len(sel_rows)}人_{datetime.now().strftime('%Y%m%d')}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key="batch_download_btn",
                    )
                elif not _bx_fail:
                    st.info("选中的网红不在当前记录中（可能已被删除）")

            st.markdown("---")

        # ---------- 单条变更挖掘人（折叠面板，两种显示模式都能用） ----------
        with st.expander("👤 单条变更挖掘人（某个博主换负责人时用）"):
            _ts_q = st.text_input("搜索博主（名字或频道ID）", key="ts_q",
                                  placeholder="输入后按回车，显示前10个匹配")
            _ts_db = get_db()
            if _ts_q.strip():
                if _ts_db:
                    _ts_rows = _ts_db.get_records_paginated(
                        page=1, page_size=10, name_query=_ts_q.strip())
                else:
                    _kw = _ts_q.strip().lower()
                    _ts_rows = [r for r in st.session_state.local_db
                                if _kw in (r.get("channel_name", "") or "").lower()
                                or _kw in (r.get("channel_id", "") or "").lower()][:10]
                if not _ts_rows:
                    st.caption("没找到匹配的博主")
                for _tr in _ts_rows:
                    _tcid = _tr.get("channel_id", "")
                    _tcur = _tr.get("discovered_by", "") or "—"
                    _tc1, _tc2, _tc3, _tc4 = st.columns([3, 1, 2.5, 1.2])
                    with _tc1:
                        _render_html(f"<span class='kol-name'>{_safe(_tr.get('channel_name', ''))}</span><br>"
                                     f"<span class='kol-sub'>现负责人：{_safe(_tcur)}</span>")
                    with _tc2:
                        st.caption("→")
                    with _tc3:
                        _tms = _ts_db.get_members() if _ts_db else sorted({
                            r.get("discovered_by", "") for r in st.session_state.local_db
                            if r.get("discovered_by")})
                        _tnew = st.selectbox("新负责人", _tms or [user_name],
                                             key=f"ts_new_{_tcid}", label_visibility="collapsed")
                    with _tc4:
                        if st.button("转移", key=f"ts_go_{_tcid}", use_container_width=True):
                            if not _tnew or _tnew == _tr.get("discovered_by", ""):
                                st.toast("新负责人和现在的一样，不用转")
                            else:
                                _ok_t = False
                                _note_t = ""
                                if _ts_db:
                                    _ok_t = _ts_db.batch_update_discoverer([_tcid], _tnew) == 1
                                    if _ok_t:
                                        # 同步改 YTS 合作表，否则下一轮 run_sync 按 collabs 把人转回去
                                        if _ts_db.sync_collabs_recruiters([_tcid], _tnew) is None:
                                            _note_t = ("；⚠️ YTS 合作表没同步上，"
                                                       "归属可能被同步改回，请稍后再转一次")
                                else:
                                    for _lr in st.session_state.local_db:
                                        if _lr.get("channel_id") == _tcid:
                                            _lr["discovered_by"] = _tnew
                                            _ok_t = True
                                if _ok_t:
                                    _invalidate_lib_caches()
                                    st.session_state["_status_change_msg"] = (
                                        f"✅ 「{_tr.get('channel_name', '')}」已转交给「{_tnew}」"
                                        + _note_t)
                                    st.rerun()
                                else:
                                    st.toast("转移失败，请稍后再试")

        if view_mode == "card":
            # 卡片模式：三列紧凑小卡片（打标按键全部收进卡片内）
            num_cols = 3
            for row_start in range(0, len(records_page), num_cols):
                cols = st.columns(num_cols)
                for j in range(num_cols):
                    idx = row_start + j
                    if idx >= len(records_page):
                        break
                    rec = records_page[idx]
                    with cols[j]:
                        with st.container():
                            # 隐藏标记：让外层容器变成卡片（见CSS :has()规则）
                            st.markdown('<div class="kol-card-marker"></div>', unsafe_allow_html=True)

                            # 批量勾选框
                            _cid = rec.get("channel_id", "")
                            st.checkbox("选", key=f"bchk_{_cid}", on_change=_on_batch_check, args=(_cid,),
                                        help="勾选后可批量操作")

                            status = rec.get("status", "新发现")
                            status_class = {"新发现": "status-new",
                                           "已发邮件": "status-emailed",
                                           "已引入": "status-onboard",
                                           "已拒绝": "status-reject",
                                           "已淘汰": "status-elim"}.get(status, "status-new")

                            name = rec.get("channel_name", "未知")
                            url = rec.get("channel_url", "#")
                            subs = rec.get("subscribers") or 0
                            score = rec.get("score_total", "-")
                            cat = rec.get("category", "")
                            ccat = rec.get("content_category", "")
                            discoverer = rec.get("discovered_by", "")
                            email = rec.get("emails", "")
                            notes = rec.get("notes", "")

                            status_date_html = _status_date_html(status, rec.get("email_sent_date"), rec.get("introduced_date"), rec.get("status_date"))

                            # Naver 网红（NV 开头）：平台标 + 邻居数口径
                            _is_nv = _cid.startswith("NV")
                            _nv_chip = ('<span class="cat-tag" style="background:#ffe3ec;color:#c2416b;">☕ Naver</span>'
                                        if _is_nv else '')
                            _stats_line = (f"👥 {subs:,} 邻居 · ⭐ 相关度 {score}" if _is_nv
                                           else f"📺 {subs:,} 订阅 · ⭐ 评分 {score}")

                            # 卡片信息（紧凑版）
                            _render_html(f"""
                            <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                                <span class="kol-name">{_safe(name)}</span>
                                <a class="kol-home" href="{url}" target="_blank">主页 ↗</a>
                            </div>
                            <div class="kol-tags">
                                <span class="status-tag {status_class}">{status}</span>
                                {_nv_chip}
                                <span class="cat-tag" title="内容垂类：频道在拍什么">🎬 {_safe(ccat) if ccat else '—'}</span>
                                <span class="cat-tag" title="带货垂类：适合挂哪类商品链接">🛍 {_safe(cat)}</span>
                            </div>
                            {status_date_html}
                            <div class="kol-stats">{_stats_line}</div>
                            <div class="kol-sub">👤 挖掘人：{_safe(discoverer) if discoverer else '—'}</div>
                            <div class="kol-email">📧 <span class="email-chip">{_safe(email) if email else '未公开'}</span></div>
                            <hr class="kol-divider">
                            """)

                            # 状态下拉（全状态：新发现 / 已发邮件 / 已引入 / 已拒绝 / 已淘汰）
                            # key 按频道ID存 + on_change 回调保存：批量改状态不会被残留旧值改回去
                            _ST_OPTS = ["新发现", "已发邮件", "已引入", "已拒绝", "已淘汰"]
                            # 组件残值优先于 index：先用库里最新状态校准，外部同步改了状态不会显示旧值。
                            # 值只从 session_state 给，不传 index —— 两个都给时 Streamlit 会忽略 index 并告警
                            st.session_state[f"st_{_cid}"] = status if status in _ST_OPTS else _ST_OPTS[0]
                            st.selectbox(
                                "状态", _ST_OPTS,
                                key=f"st_{_cid}", label_visibility="collapsed",
                                on_change=_on_row_status_change, args=(_cid, rec, f"st_{_cid}"),
                            )

                            # 刷新 / 删除 / 备注
                            c_rc, c_rm, c_nt = st.columns([1.5, 1.5, 4])
                            with c_rc:
                                is_owner = discoverer == st.session_state.get("user_name", "")
                                if is_owner:
                                    do_refresh = st.button("🔄 刷新", key=f"rc_{idx}", help="刷新数据",
                                                           use_container_width=True)
                                else:
                                    st.button("🔄 刷新", key=f"rc_{idx}", help="只能刷新自己挖掘的网红",
                                              disabled=True, use_container_width=True)
                                    do_refresh = False
                            with c_rm:
                                do_remove = st.button("🗑 移除", key=f"rm_{idx}", help="从库中移除",
                                                      use_container_width=True)
                            with c_nt:
                                st.session_state.setdefault(f"ntbase_{_cid}", notes)
                                st.text_input("备注", value=notes, key=f"nt_{_cid}",
                                              placeholder="例：已发邮件、回复快、要价高...",
                                              label_visibility="collapsed",
                                              on_change=_note_keystroke, args=(_cid,))

                            # BD邮件（弹窗形式，正文一键复制）
                            if st.button("📧 生成BD邮件", key=f"genmail_db_{idx}", use_container_width=True):
                                bd_email_dialog(rec, in_lib=True)

                            # 单条刷新处理
                            if do_refresh:
                                ok, msg = _refresh_one_channel(
                                    rec.get("channel_id", ""), name, rec.get("category", ""), owner=discoverer
                                )
                                if ok:
                                    st.success(msg)
                                else:
                                    st.error(msg)

                            # 删除处理（弹窗二次确认，防手滑误删）
                            if do_remove:
                                _remove_confirm_dialog(rec)
        else:
            # 列表模式：一行一个博主，字段对齐成表格，适合快速扫全库
            for idx, rec in enumerate(records_page):
                with st.container():
                    # 隐藏标记：让外层容器变成列表行（见CSS :has()规则）
                    st.markdown('<div class="kol-row-marker"></div>', unsafe_allow_html=True)

                    status = rec.get("status", "新发现")
                    name = rec.get("channel_name", "未知")
                    url = rec.get("channel_url", "#")
                    subs = rec.get("subscribers") or 0
                    score = rec.get("score_total", "-")
                    cat = rec.get("category", "")
                    ccat = rec.get("content_category", "")
                    discoverer = rec.get("discovered_by", "")
                    email = rec.get("emails", "")

                    # 一行四列：勾选 · 主体信息(手写HTML网格) · 状态 · 邮件
                    # 刷新/移除收进顶部批量操作栏（刷新选中 / 批量删除），行内不再放按钮：
                    # 每个 Streamlit 控件都拖着自己的外边距，行内控件越少列越齐。
                    _cid = rec.get("channel_id", "")
                    r0, r1, r5, r7 = st.columns([0.35, 6.6, 1.5, 1.1])
                    with r0:
                        st.checkbox("选", key=f"bchk_{_cid}", on_change=_on_batch_check, args=(_cid,),
                                    label_visibility="collapsed", help="勾选后可批量操作")
                    # Naver 网红（NV 开头）：平台标 + 邻居数口径
                    _is_nv_l = _cid.startswith("NV")
                    _nv_chip_l = ('<span class="cat-tag" style="background:#ffe3ec;color:#c2416b;">☕ Naver</span> '
                                  if _is_nv_l else '')
                    _subs_icon = "👥" if _is_nv_l else "📺"
                    with r1:
                        # 主体五格用 CSS grid 排，所有行共用同一套列宽 → 天然对齐，
                        # 不再靠多个 st.columns 各自顶格拼凑。
                        _render_html(
                            '<div class="rowgrid">'
                            f'<div class="rg-name"><span class="row-name"><a href="{url}" target="_blank">{_safe(name)}</a></span> {_nv_chip_l}'
                            f'<br><span class="row-email">📧 {_safe(email) if email else "未公开"}</span></div>'
                            f'<div class="rg-cats"><span class="cat-tag row-cat" title="内容垂类：频道在拍什么">🎬 {_safe(ccat) if ccat else "—"}</span>'
                            f'<span class="cat-tag row-cat" title="带货垂类：适合挂哪类商品链接">🛍 {_safe(cat)}</span></div>'
                            f'<div class="rg-num"><span class="row-num">{_subs_icon} {subs:,}</span></div>'
                            f'<div class="rg-num"><span class="row-num">⭐ {score}</span></div>'
                            f'<div class="rg-who"><span class="row-who">👤 {_safe(discoverer) if discoverer else "—"}</span></div>'
                            '</div>'
                        )
                    with r5:
                        _ST_OPTS_L = ["新发现", "已发邮件", "已引入", "已拒绝", "已淘汰"]
                        # 组件残值优先于 index：先用库里最新状态校准，外部改了不会显示旧值。
                        # 值只从 session_state 给，不传 index —— 两个都给时 Streamlit 会忽略 index 并告警
                        st.session_state[f"lst_{_cid}"] = status if status in _ST_OPTS_L else _ST_OPTS_L[0]
                        st.selectbox(
                            "状态", _ST_OPTS_L,
                            key=f"lst_{_cid}", label_visibility="collapsed",
                            on_change=_on_row_status_change, args=(_cid, rec, f"lst_{_cid}"),
                        )
                        _status_date = _status_date_html(status, rec.get("email_sent_date"), rec.get("introduced_date"), rec.get("status_date"))
                        if _status_date:
                            _render_html(_status_date)
                    with r7:
                        do_mail = st.button("📧 邮件", key=f"lmail_{idx}", use_container_width=True)
                    if do_mail:
                        bd_email_dialog(rec, in_lib=True)

        # 导出（点按钮才拉全库；旧版每次页面刷新都搬一遍整库，含缩略图大字段）
        st.markdown("---")
        if st.button("📥 导出网红库 (Excel)", key="export_all_btn"):
            with st.spinner("正在整理全库数据…"):
                all_records, _ex_fail = get_all_records_safe()
            if _ex_fail:
                # 读失败时 all_records 是空表：写成空快照会让面板显示"库里暂时没有可导出的数据"，
                # 像整库被清空了；这里宁可不出下载按钮，也不能给出一个空表
                st.session_state.pop("_export_rows", None)
                st.error("这次没读到库（数据库或网络抖动），导出已中止。数据没有丢，稍等再点一次即可")
            else:
                st.session_state["_export_rows"] = [{
                    "频道名": r.get("channel_name", ""), "链接": r.get("channel_url", ""),
                    "内容垂类": r.get("content_category", ""),
                    "可带货垂类": _cat_export_label(r.get("category", "")), "订阅量": r.get("subscribers", 0),
                    "评分": r.get("score_total", ""), "状态": r.get("status", ""),
                    "邮箱": r.get("emails", ""), "挖掘人": r.get("discovered_by", ""),
                    "备注": r.get("notes", ""), "添加日期": r.get("added_date", ""),
                    "发邮件日期": r.get("email_sent_date", ""),
                    # 历史脏数据里有人早就离开了「已引入」却还留着引入日期，
                    # 导出只看当前状态，别让表里出现「已淘汰 + 有引入日期」这种自相矛盾的行
                    "引入日期": (r.get("introduced_date", "")
                                 if r.get("status") == "已引入" else ""),
                } for r in all_records]
        if st.session_state.get("_export_rows") is not None:
            export_rows = st.session_state["_export_rows"]
            if export_rows:
                buffer = BytesIO()
                _xlsx_df(export_rows).to_excel(buffer, index=False, engine="openpyxl")
                st.download_button(
                    "⬇️ 点我下载文件", data=buffer.getvalue(),
                    file_name=f"网红库_{datetime.now().strftime('%Y%m%d')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            else:
                st.info("库里暂时没有可导出的数据")
            if st.button("✖ 收起导出", key="export_collapse"):
                st.session_state.pop("_export_rows", None)
                st.rerun()


with tab_database:
    _library_fragment()


# ============================================================
# Tab 3: 批量导入
# ============================================================

with tab_import:
    st.markdown("### 批量导入已有合作博主")
    st.markdown("把 YouTube 链接或频道ID粘贴进来，导入后搜索时会自动跳过这些人。")
    st.markdown("")

    st.markdown("**每行一个：链接 + 空格 + 发邮件日期 + 空格 + 挖掘人（日期/挖掘人都可不写）：**")
    st.code("""https://www.youtube.com/@handle 2026-08-01 艾薇李   ← 链接 + 日期 + 挖掘人
https://www.youtube.com/@handle 2026-08-01        ← 不写挖掘人就算你的
https://www.youtube.com/@handle                   ← 不写日期就按今天
@handle 2026/7/15                                 ← 只粘贴handle也行，日期格式随意""", language=None)
    st.caption("链接什么格式都行：主页链接、/channel/UC…、老式 /user/ 和 /c/ 链接、视频/Shorts 链接（自动反查所属频道）、m./music. 开头、带参数（?si=…）都能识别。")
    st.markdown("")

    col_u1, col_u2 = st.columns([2, 1])
    with col_u1:
        up_file = st.file_uploader("方式一：上传 Excel（第1列链接，第2列日期，第3列挖掘人）", type=["xlsx", "xls"])
    with col_u2:
        _tpl_buf = BytesIO()
        pd.DataFrame([
            ["链接", "发邮件日期", "挖掘人"],
            ["https://www.youtube.com/@handle", "2026-08-01", "艾薇李"],
            ["https://www.youtube.com/@handle2", "", ""],
            ["@handle3", "2026/7/15", "小美"],
        ]).to_excel(_tpl_buf, index=False, engine="openpyxl")
        st.download_button(
            "📄 下载 Excel 模板", data=_tpl_buf.getvalue(),
            file_name="批量导入模板.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        st.caption("日期、挖掘人两列可空：日期空着按今天，挖掘人空着算你的")

    up_lines, up_dates, up_by = [], {}, {}
    if up_file is not None:
        try:
            up_lines, up_dates, up_by = parse_import_excel(up_file)
            if up_lines:
                st.success(f"Excel 读到 {len(up_lines)} 个链接，其中 {len(up_dates)} 个带日期、{len(up_by)} 个带挖掘人")
            else:
                st.warning("Excel 里没读到有效链接，看看是不是空表")
        except Exception:
            st.error("Excel 读取失败，请另存为 .xlsx 格式再传")

    import_text = st.text_area(
        "方式二：直接粘贴链接或ID", height=200,
        placeholder="每行一个频道链接或ID...",
    )

    col_i1, col_i2 = st.columns([1, 1])
    with col_i1:
        import_status = st.selectbox("导入后标记为", ["已发邮件", "新发现"])
    with col_i2:
        update_existing = st.checkbox(
            "库里已有的博主：顺便更新状态和日期",
            value=True,
            help="上次导入过的博主会按这次的标记和发邮件日期刷新；关掉则已有的不动",
        )

    st.caption("导入时会自动补全和挖掘一样的数据：粉丝数、近10条均播、播订比、邮箱、评分、AI垂类（比之前稍慢一点，属正常）")

    if st.button("📥 开始导入", use_container_width=True):
        # 数据来源：传了Excel就用Excel，否则用粘贴的文本
        if up_file is not None:
            lines, line_dates, line_by = up_lines, up_dates, up_by
        else:
            lines, line_dates, line_by = [], {}, {}
            for rl in [l.strip() for l in import_text.strip().split("\n") if l.strip()]:
                link, d, by = split_line_meta(rl)
                if link:
                    lines.append(link)
                    if d:
                        line_dates[link] = d
                    if by:
                        line_by[link] = by

        if not lines:
            st.warning("没有可导入的链接：看看Excel内容，或先粘贴链接")
        elif not st.session_state.api_key:
            st.error("需要 YouTube API Key 来查询频道信息")
        else:
            db = get_db()
            with st.spinner(f"正在导入 {len(lines)} 个频道，并自动补全数据（播放量/邮箱/评分/AI垂类，稍等～）"):
                if db:
                    result = db.import_existing(
                        lines, st.session_state.api_key,
                        st.session_state.quota, status=import_status,
                        imported_by=st.session_state.user_name,
                        line_dates=line_dates, update_existing=update_existing,
                        line_by=line_by,
                    )
                    parts = [f"新增 {result['success']}"]
                    if result.get("updated"):
                        parts.append(f"更新 {result['updated']}")
                    skipped_left = result["skipped"] - result.get("updated", 0)
                    if skipped_left > 0:
                        parts.append(f"跳过（已存在）{skipped_left}")
                    parts.append(f"失败 {result['failed']}")
                    msg = "✅ 导入完成：" + "，".join(parts)
                    if result["failed"] > 0:
                        msg += "（失败 = 链接格式无法识别，或频道已不存在）"
                    st.success(msg)
                    if result.get("failed_lines"):
                        _show_import_failures(result["failed_lines"], result.get("failed_reasons", {}))
                else:
                    # 本地模式
                    _fail_reasons = {}
                    resolved, bad_lines, raw_map = resolve_channel_ids(
                        lines, st.session_state.api_key, st.session_state.quota,
                        _fail_reasons)
                    chs = get_channels(resolved, st.session_state.api_key, st.session_state.quota)
                    # 和 Supabase 模式一样走补全（播放/邮箱/评分/AI 垂类）
                    from database import enrich_import_channels
                    chs = enrich_import_channels(chs, st.session_state.api_key, st.session_state.quota)
                    today = datetime.now().strftime("%Y-%m-%d")
                    now = datetime.now().strftime("%Y-%m-%d %H:%M")
                    have = {c.get("channel_id"): c for c in st.session_state.local_db}
                    added, updated = 0, 0
                    for cid, info in chs.items():
                        sent = line_dates.get(raw_map.get(cid, "")) or today
                        if cid in have:
                            if update_existing:
                                rec = have[cid]
                                rec["status"] = import_status
                                rec["status_date"] = now
                                if import_status == "已发邮件":
                                    rec["email_sent_date"] = sent
                                updated += 1
                            continue
                        info["status"] = import_status
                        info["status_date"] = now
                        info["email_sent_date"] = sent if import_status == "已发邮件" else None
                        info["discovered_by"] = line_by.get(raw_map.get(cid, "")) or st.session_state.user_name
                        info["notes"] = "批量导入"
                        info["score_total"] = info.get("scores", {}).get("total", 0)
                        st.session_state.local_db.append(info)
                        added += 1
                    st.success(f"✅ 已导入 {added} 个频道，更新 {updated} 个（本地模式），无法识别 {len(bad_lines)} 行")
                    if bad_lines:
                        _show_import_failures(bad_lines, _fail_reasons)

    st.markdown("---")
    with st.expander("🔄 一键补全旧数据（以前导入、缺播放/评分/邮箱的老记录）"):
        st.caption(
            "只动数据为空的老记录，已补全的不会重复动；YouTube 已删除的频道自动跳过。"
            "几百个要点几分钟，跑的时候别关页面。"
        )
        if st.button("🔄 开始补全", use_container_width=True):
            if not st.session_state.api_key:
                st.error("需要先填 YouTube API Key")
            else:
                _db = get_db()
                if not _db:
                    st.warning("补全要连团队公共库，本地测试模式用不了")
                elif not hasattr(_db, "backfill_sparse"):
                    st.error("站点还在跑旧版本代码，请按 ⌘⇧R 强制刷新页面后再试")
                else:
                    _bar = st.progress(0.02, text="正在拉取库里数据…")
                    try:
                        _res = _db.backfill_sparse(
                            st.session_state.api_key, st.session_state.quota,
                            status_cb=lambda p, t: _bar.progress(p, text=t),
                        )
                        _bar.progress(1.0, text="补全完成")
                        if _res["total"] == 0:
                            st.success("✅ 库里没有等待补全的旧记录")
                        else:
                            st.success(
                                f"✅ 补全完成：补好 {_res['done']} 个，"
                                f"频道已消失跳过 {_res['gone']} 个，失败 {_res['failed']} 个"
                            )
                    except Exception as _e:
                        _bar.progress(1.0, text="补全中断")
                        st.error(f"补全出错：{type(_e).__name__}: {_e}（已补的不会丢，可再点一次继续）")


# ============================================================
# Tab: Naver 挖掘（Cafe / 博客）
# ============================================================

def _nv_card_html(c: dict) -> str:
    """Naver 候选卡片：平台标 + 邻居数（门槛参考）+ 活跃 cafe/帖子 + 博客链接"""
    is_cafe = c.get("platform") == "naver_cafe"
    plat = "☕ Cafe活跃" if is_cafe else "📝 博客"
    nb = c.get("subscribers", 0)
    nb_html = (f"<b>{nb:,}</b> 邻居" if c.get("neighbors_known")
               else "<span style='color:#b98a9b;'>邻居数未获取</span>")
    cafes = "、".join(c.get("cafe_names", [])) if is_cafe else ""
    titles = " / ".join((c.get("recent_titles") or [])[:2])
    blog_line = ""
    if c.get("blog_home"):
        blog_line = (f"<div class='kol-sub'>📝 博客：<a href='{c['blog_home']}' "
                     f"target='_blank'>{c['blog_home']}</a></div>")
    cafe_line = f"<div class='kol-sub'>☕ 活跃于：{_safe(cafes)}</div>" if cafes else ""
    cnt = c.get("post_count", 0)
    cnt_line = f"<div class='kol-sub'>📄 相关帖子 {cnt} 条</div>" if cnt else ""
    return f"""
    <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
        <span class="kol-name">{_safe(c.get('channel_name', '') or '（无昵称）')}</span>
        <a class="kol-home" href="{c.get('channel_url', '#')}" target="_blank">主页 ↗</a>
    </div>
    <div class="kol-tags">
        <span class="cat-tag" style="background:#ffe3ec;color:#c2416b;">{plat}</span>
        <span class="cat-tag">👥 {nb_html}</span>
    </div>
    {cafe_line}
    {cnt_line}
    {blog_line}
    <div class="kol-sub" style="color:#9c7b88;">{_safe(titles[:120]) if titles else ''}</div>
    <hr class="kol-divider">
    """


def _nv_existing_ids() -> tuple[set, bool]:
    """Naver 库里「还在库中」的 channel_id（去重用，和 YouTube 库互不相干）。
    复用列表缓存，不再单独发一次全表请求；软删除的不算，否则移除后永远加不回来。"""
    db = get_naver_db()
    if not db:
        return {r.get("channel_id", "") for r in st.session_state.local_db_naver}, False
    recs, failed = _get_nv_lib_records()
    return {r.get("channel_id", "") for r in recs if r.get("channel_id")}, failed


def _nv_add_selected(selected: list) -> None:
    """AI 定垂类 → 去重 → 入 Naver 独立表。邻居数只是门槛不进评分，总分取 AI 相关度。"""
    if not selected:
        st.warning("先勾选要添加的候选")
        return
    db = get_naver_db()
    if db:
        ready, _err = _nv_table_ready_cached()
        if not ready:
            _nv_table_guidance("add")
            return
    existing, _dedup_failed = _nv_existing_ids()
    if _dedup_failed:
        st.warning("⚠️ 这次没读到 Naver 库，重复检查可能不准（已在库里的人可能被再加一次）。")
    fresh, dup = [], []
    _seen_fresh = set()
    for c in selected:
        if c["channel_id"] in existing:
            dup.append(c)
        elif c["channel_id"] not in _seen_fresh:
            _seen_fresh.add(c["channel_id"])
            fresh.append(c)
    if dup:
        st.info(f"已在 Naver 库中跳过 {len(dup)} 人：" +
                "、".join(d.get("channel_name", "") for d in dup[:5]))
    if not fresh:
        return
    box = st.empty()
    box.info("🤖 AI 正在定垂类、打相关度…")
    try:
        analyze_channels(fresh, status_cb=lambda m: box.info(f"🔍 {m}"))
    except Exception as e:
        box.warning(f"AI 分析失败（{e}），按中性值处理")
    box.empty()
    user_name = st.session_state.get("user_name", "")
    ok_n, fail_n = 0, 0
    for c in fresh:
        if c.get("ai_category"):
            c["category"] = c["ai_category"]
        c["scores"] = naver_scores(c.get("ai_relevance", 50))
        if db:
            if db.add_influencer(c, discovered_by=user_name):
                ok_n += 1
            else:
                fail_n += 1
        else:
            c2 = dict(c)
            c2["status"] = "新发现"
            c2["added_date"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            c2["discovered_by"] = user_name
            c2["score_total"] = c["scores"]["total"]
            st.session_state.local_db_naver.append(c2)
            ok_n += 1
    _invalidate_lib_caches()
    if db:
        st.success(f"✅ 已加入 Naver 网红库 {ok_n} 人" + (f"，失败 {fail_n} 人" if fail_n else ""))
    else:
        st.success(f"✅ 已加入 {ok_n} 人（本地模式）")
    for c in fresh:
        for pf in ("nvchk_a_", "nvchk_b_", "nvchk_m_"):
            st.session_state.pop(pf + c["channel_id"], None)


def _apply_nv_status_change(rec: dict, new_status: str) -> bool:
    """Naver 库的状态变更（写 naver_influencers，不碰 YouTube 库）"""
    cid = rec.get("channel_id", "")
    db = get_naver_db()
    if db:
        if not db.update_status(cid, new_status):
            return False
        _nv_cache_patch(cid, status=new_status)
        return True
    for lr in st.session_state.local_db_naver:
        if lr.get("channel_id") == cid:
            _apply_status_date(lr, new_status)
            return True
    return False


def _on_nv_status_change(cid: str, rec: dict, widget_key: str):
    """Naver 库状态下拉的 on_change 回调"""
    val = st.session_state.get(widget_key)
    if not val or val == rec.get("status", "新发现"):
        return
    ok = _apply_nv_status_change(rec, val)
    _name = rec.get("channel_name", "")
    if ok:
        st.session_state["_nv_status_msg"] = f"✅ 「{_name}」已改为 {val}"
    else:
        st.session_state["_nv_status_msg"] = f"⚠️ 「{_name}」没改成，刷新页面重试"


def _on_nv_note_keystroke(cid: str):
    """Naver 库备注输入即保存"""
    db = get_naver_db()
    val = st.session_state.get(f"nvnt_{cid}", "")
    if db:
        db.update_notes(cid, val)
        _nv_cache_patch(cid, notes=val)     # 就地同步缓存，别整库重读
    else:
        for lr in st.session_state.local_db_naver:
            if lr.get("channel_id") == cid:
                lr["notes"] = val
                break


def _nv_render_candidates(cands: list, lo: int, hi: int, key_prefix: str) -> list:
    """渲染候选卡片：邻居数达标的可勾选；未获取的折叠展示；不达标的折叠隐藏。
    返回本次勾选的候选列表。"""
    # 按 channel_id 去重：同一人出现两次会撞 checkbox key 使整页崩溃
    _seen_ids, _uniq = set(), []
    for _c in cands:
        if _c.get("channel_id") not in _seen_ids:
            _seen_ids.add(_c.get("channel_id"))
            _uniq.append(_c)
    cands = _uniq
    in_range, out_range, unknown = [], [], []
    for c in cands:
        if not c.get("neighbors_known"):
            unknown.append(c)
        elif lo <= c.get("subscribers", 0) <= hi:
            in_range.append(c)
        else:
            out_range.append(c)
    selected = []
    if in_range:
        st.markdown(f"**✅ 邻居数达标（{lo:,}–{hi:,}）· {len(in_range)} 人**")
        for c in in_range:
            c1, c2 = st.columns([0.4, 9.6])
            with c1:
                if st.checkbox("选", key=f"{key_prefix}_{c['channel_id']}",
                               label_visibility="collapsed",
                               help="勾选后点下方按钮入库"):
                    selected.append(c)
            with c2:
                _render_html(_nv_card_html(c))
    if unknown:
        with st.expander(f"🔘 邻居数未获取 · {len(unknown)} 人（也可勾选，入库按内容判断）"):
            for c in unknown:
                c1, c2 = st.columns([0.4, 9.6])
                with c1:
                    if st.checkbox("选", key=f"{key_prefix}_{c['channel_id']}",
                                   label_visibility="collapsed"):
                        selected.append(c)
                with c2:
                    _render_html(_nv_card_html(c))
    if out_range:
        with st.expander(f"🚫 邻居数不在门槛内 · {len(out_range)} 人（点开查看）"):
            for c in out_range:
                _render_html(_nv_card_html(c))
    return selected


with tab_naver:
    st.markdown("### 挖掘 Naver Cafe / 博客网红")
    st.markdown("两条路：**关键词自动挖掘**（需 Naver Key）和 **手动名单**（直接贴博客链接，不需 Key）。"
                "邻居数（博客粉丝）只做门槛筛选、不影响评分；入库后进「Naver网红库」，和 YouTube 库完全分开。")
    st.markdown("")

    # 独立表建好了吗？没建就先引导（只需建一次；探测结果有缓存，不会每次点击都查库）
    if get_naver_db() is not None:
        _tbl_ready, _ = _nv_table_ready_cached()
        if not _tbl_ready:
            _nv_table_guidance("top")

    # 邻居数门槛：数字区间（只筛选、不打分）
    _nc1, _nc2, _nc3 = st.columns([1, 1, 2.5])
    with _nc1:
        _nv_lo = st.number_input("👥 邻居数下限", 0, 1000000, 3000, step=500,
                                 key="nv_lo_input", help="博客粉丝数低于这个值的不显示，不参与评分")
    with _nc2:
        _nv_hi = st.number_input("👥 邻居数上限", 0, 1000000, 50000, step=500,
                                 key="nv_hi_input", help="博客粉丝数高于这个值的不显示（太大请不起）")
    with _nc3:
        st.caption("邻居数门槛：只用来筛选、不参与评分，随时可改")
    if _nv_lo > _nv_hi:
        _nv_lo, _nv_hi = _nv_hi, _nv_lo

    _nv_id = st.session_state.get("naver_id", "").strip()
    _nv_secret = st.session_state.get("naver_secret", "").strip()
    _nv_proxy = st.session_state.get("naver_proxy", "").strip()

    # 网络自检：挖不到人时先点这里定位原因（线上服务器常被 Naver 拦）
    with st.expander("🩺 网络自检：挖不到网红？先点我测一下"):
        if st.button("🔍 测试 Naver 连接", key="nv_net_check", use_container_width=True):
            with st.spinner("测试中（正在抓一个真实博客的邻居数）…"):
                _chk = get_blog_stats("modubig", proxy=_nv_proxy)
            if _chk:
                st.success(f"✅ Naver 连接正常！测试博客邻居数抓到了：{_chk['neighbors']:,}。可以正常挖掘。")
            else:
                st.error("❌ 连不上 Naver：这个环境抓不到 Naver 页面。"
                         "Naver 会拦海外/云服务器——请在**你自己电脑**上跑 kol-finder"
                         "（终端：cd ~/Desktop/kol-finder 然后 streamlit run app.py）；"
                         "如果已经在自己电脑上，去「⚙️ 筛选设置」的 Naver 区把代理填上 "
                         "socks5h://127.0.0.1:13659 再试。")

    nv_tab_a, nv_tab_b, nv_tab_lib = st.tabs(["🔎 关键词挖掘", "📋 手动名单", "📁 Naver网红库"])

    with nv_tab_a:
        if not naver_ready(_nv_id, _nv_secret):
            st.info("👈 关键词挖掘需要 Naver API Key：在「⚙️ 筛选设置」页填入（附免费申请步骤）。"
                    "没有 Key 也可以先用右边的「📋 手动名单」直接贴博客链接。")
        # 关键词输入包进表单：打字时不再整页重演，点「开始挖掘」才跑
        with st.form("nv_mine_form", clear_on_submit=False):
            _nv_kw = st.text_input("韩语关键词", key="nv_kw",
                                   placeholder="例：자취방 꾸미기 가성비 / 원룸 수납 / 리뷰 체험단 …")
            if st.form_submit_button("🔍 开始挖掘", key="nv_search_btn", use_container_width=True):
                if not naver_ready(_nv_id, _nv_secret):
                    st.warning("请先填 Naver Client ID / Secret（顶部 ⚙️ 筛选设置页）")
                elif not _nv_kw.strip():
                    st.warning("先输入关键词")
                else:
                    _box = st.empty()
                    with st.spinner("挖掘中：搜帖子 → 识别发帖人 → 查邻居数…"):
                        try:
                            _res = mine_by_keyword(_nv_kw.strip(), _nv_id, _nv_secret,
                                                   proxy=_nv_proxy,
                                                   progress_cb=lambda m: _box.info(f"🔍 {m}"))
                            st.session_state.nv_mine = _res
                            st.session_state.nv_mine_kw = _nv_kw.strip()
                        except Exception as _e:
                            st.error(f"挖掘出错：{type(_e).__name__}: {_e}")
                    _box.empty()

        _res = st.session_state.get("nv_mine")
        if _res:
            for _e in _res.get("errors", []):
                st.warning(_e)
            _bc = _res.get("blogger_candidates", [])
            _cc = _res.get("cafe_candidates", [])
            st.markdown(f"关键词「{st.session_state.get('nv_mine_kw', '')}」：挖到 "
                        f"**{len(_bc)} 位博主**（带邻居数）+ **{len(_cc)} 位 cafe 活跃成员**")
            if _bc and not any(c.get("neighbors_known") for c in _bc):
                st.warning("⚠️ 邻居数全部没抓到：当前环境连不上 Naver 博客页。"
                           "点上方「🩺 网络自检」定位原因（线上服务器会被 Naver 拦，请在自己电脑上跑）")
            _sel_b = _nv_render_candidates(_bc, _nv_lo, _nv_hi, "nvchk_a") if _bc else []
            _sel_c = _nv_render_candidates(_cc, _nv_lo, _nv_hi, "nvchk_b") if _cc else []
            if not _bc and not _cc:
                st.info("这次没挖到候选：换个关键词试试（韩语垂类词+场景词效果更好）")
            _sel_all = _sel_b + _sel_c
            if st.button(f"🤖 AI 分析并加入网红库（已选 {_sel_all.__len__()} 人）",
                         key="nv_add_mine", use_container_width=True):
                _nv_add_selected(_sel_all)
                st.session_state.pop("nv_mine", None)
                st.rerun()
            _posts = _res.get("cafe_posts", [])
            if _posts:
                with st.expander(f"🔗 本次 cafe 帖子清单（{_posts.__len__()} 条，点开可在浏览器手动查看）"):
                    st.markdown("\n".join(
                        f"- [{_safe(p['title'][:60])}]({p['link']}) · {_safe(p['cafename'])}"
                        for p in _posts[:60]))

    with nv_tab_b:
        st.markdown("每行一个：**博客链接**（最准，不需 Key）/ **cafe 帖子链接**（自动识别发帖人）/ "
                    "**昵称**（需要 Naver Key 才能帮她找博客）")
        _nv_lines = st.text_area("名单", key="nv_manual_text", height=160,
                                 placeholder="https://blog.naver.com/xxxxx\n"
                                             "https://cafe.naver.com/clubname/123456\n정보소식통")
        if st.button("🔍 补全数据", key="nv_manual_btn", use_container_width=True):
            if not _nv_lines.strip():
                st.warning("先粘贴名单")
            else:
                _box2 = st.empty()
                with st.spinner("补全中：找博客 → 查邻居数…"):
                    try:
                        _cands, _failed = resolve_manual_list(
                            _nv_lines, _nv_id, _nv_secret, proxy=_nv_proxy,
                            progress_cb=lambda m: _box2.info(f"🔍 {m}"))
                        st.session_state.nv_manual = {"cands": _cands, "failed": _failed}
                    except Exception as _e:
                        st.error(f"补全出错：{type(_e).__name__}: {_e}")
                _box2.empty()

        _man = st.session_state.get("nv_manual")
        if _man:
            if _man["failed"]:
                with st.expander(f"⚠️ {_man['failed'].__len__()} 条没补全（点开看原因）"):
                    for _f in _man["failed"]:
                        st.text(f"{_f['line'][:50]} — {_f['reason']}")
            if _man["cands"]:
                _sel_m = _nv_render_candidates(_man["cands"], _nv_lo, _nv_hi, "nvchk_m")
                if st.button(f"🤖 AI 分析并加入网红库（已选 {_sel_m.__len__()} 人）",
                             key="nv_add_manual", use_container_width=True):
                    _nv_add_selected(_sel_m)
                    st.session_state.pop("nv_manual", None)
                    st.rerun()
            elif not _man["failed"]:
                st.info("没有可补全的候选")

    with nv_tab_lib:
        # 状态变更提示（上一轮操作留下的）
        _nv_msg = st.session_state.pop("_nv_status_msg", None)
        if _nv_msg:
            (st.success if _nv_msg.startswith("✅") else st.warning)(_nv_msg)

        _ndb = get_naver_db()
        _nv_records = None
        _nv_read_failed = False
        if _ndb:
            _ready2, _ = _nv_table_ready_cached()
            if _ready2:
                _nv_records, _nv_read_failed = _get_nv_lib_records()
            else:
                _nv_table_guidance("lib")
        else:
            _nv_records = list(st.session_state.local_db_naver)

        if _nv_records is not None:
            if _nv_read_failed and not _nv_records:
                st.error("⚠️ 这次没读到 Naver 库（网络或权限问题）。"
                         "下面显示「空」不代表真没有数据，刷新页面重试即可。")
            elif _nv_read_failed:
                st.warning("⚠️ 这次没读到 Naver 库最新数据，下面显示的是上一次的结果，"
                           "刚做的改动可能还没体现，刷新页面重试。")
            elif not _nv_records:
                st.info("Naver 库还是空的——去「🔎 关键词挖掘」或「📋 手动名单」加几个人吧")
            else:
                _n_total = len(_nv_records)
                _n_by_status = {}
                for _r in _nv_records:
                    _n_by_status[_r.get("status", "新发现")] = _n_by_status.get(_r.get("status", "新发现"), 0) + 1
                _summary = " · ".join(f"{k} {v}" for k, v in _n_by_status.items())
                st.markdown(f"**共 {_n_total} 人** · {_summary}")
                st.markdown("")

            for _idx, _rec in enumerate(_nv_records):
                with st.container():
                    _cid = _rec.get("channel_id", "")
                    _name = _rec.get("channel_name", "未知")
                    _url = _rec.get("channel_url", "#")
                    _subs = _rec.get("subscribers") or 0
                    _cat = _rec.get("category", "")
                    _ccat = _rec.get("content_category", "")
                    _status = _rec.get("status", "新发现")
                    _notes = _rec.get("notes", "")
                    _who = _rec.get("discovered_by", "")
                    _status_class = {"新发现": "status-new", "已发邮件": "status-emailed",
                                     "已引入": "status-onboard", "已拒绝": "status-reject",
                                     "已淘汰": "status-elim"}.get(_status, "status-new")

                    _render_html(f"""
                    <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px;">
                        <span class="kol-name">{_safe(_name)}</span>
                        <a class="kol-home" href="{_url}" target="_blank">主页 ↗</a>
                    </div>
                    <div class="kol-tags">
                        <span class="status-tag {_status_class}">{_status}</span>
                        <span class="cat-tag" style="background:#ffe3ec;color:#c2416b;">☕ Naver</span>
                        <span class="cat-tag">👥 {_subs:,} 邻居</span>
                        <span class="cat-tag" title="内容垂类">🎬 {_safe(_ccat) if _ccat else '—'}</span>
                        <span class="cat-tag" title="带货垂类">🛍 {_safe(_cat)}</span>
                    </div>
                    <div class="kol-sub">👤 挖掘人：{_safe(_who) if _who else '—'}</div>
                    <hr class="kol-divider">
                    """)

                    _c1, _c2, _c3 = st.columns([1.2, 2.4, 2.6])
                    with _c1:
                        _NV_ST_OPTS = ["新发现", "已发邮件", "已引入", "已拒绝", "已淘汰"]
                        st.session_state[f"nvst_{_cid}"] = _status
                        st.selectbox("状态", _NV_ST_OPTS,
                                     index=_NV_ST_OPTS.index(_status) if _status in _NV_ST_OPTS else 0,
                                     key=f"nvst_{_cid}", label_visibility="collapsed",
                                     on_change=_on_nv_status_change, args=(_cid, _rec, f"nvst_{_cid}"))
                    with _c2:
                        st.text_input("备注", value=_notes, key=f"nvnt_{_cid}",
                                      placeholder="例：已发邮件、回复快...",
                                      label_visibility="collapsed",
                                      on_change=_on_nv_note_keystroke, args=(_cid,))
                    with _c3:
                        _b1, _b2, _b3 = st.columns(3)
                        with _b1:
                            _is_owner_nv = _who == st.session_state.get("user_name", "")
                            if _is_owner_nv or not _who:
                                _do_nv_refresh = st.button("🔄 刷新", key=f"nvrf_{_cid}",
                                                           use_container_width=True, help="重新查邻居数")
                            else:
                                st.button("🔄 刷新", key=f"nvrf_{_cid}", use_container_width=True,
                                          help="只能刷新自己挖掘的网红", disabled=True)
                                _do_nv_refresh = False
                        with _b2:
                            _do_nv_remove = st.button("🗑 移除", key=f"nvrm_{_cid}",
                                                      use_container_width=True)
                        with _b3:
                            _do_nv_mail = st.button("📧 邮件", key=f"nvml_{_cid}",
                                                    use_container_width=True)

                    if _do_nv_refresh:
                        _ok, _msg = _refresh_one_channel(_cid, _name, _cat, owner=_who)
                        (st.success if _ok else st.error)(_msg)

                    if _do_nv_mail:
                        bd_email_dialog(_rec, in_lib=True, naver=True)

                    # 移除二次确认
                    if _do_nv_remove:
                        st.session_state[f"_nv_del_{_cid}"] = True
                    if st.session_state.get(f"_nv_del_{_cid}"):
                        st.warning(f"确定要把「{_name}」从 Naver 库移除吗？")
                        _d1, _d2, _ = st.columns([1, 1, 3])
                        with _d1:
                            _sure = st.button("确定移除", key=f"nvdl_ok_{_cid}",
                                              use_container_width=True)
                        with _d2:
                            _no = st.button("取消", key=f"nvdl_no_{_cid}", use_container_width=True)
                        if _no:
                            st.session_state.pop(f"_nv_del_{_cid}", None)
                            st.rerun()
                        if _sure:
                            _del_ok = True
                            if _ndb:
                                try:
                                    _del_ok = bool(_ndb.remove(_cid))
                                except Exception:
                                    _del_ok = False
                            if _del_ok:
                                if _ndb:
                                    _nv_cache_drop(_cid)
                                else:
                                    st.session_state.local_db_naver = [
                                        r for r in st.session_state.local_db_naver
                                        if r.get("channel_id") != _cid]
                                st.session_state.pop(f"_nv_del_{_cid}", None)
                                st.session_state["_nv_status_msg"] = f"🗑 已移除「{_name}」"
                            else:
                                # 移除没成却照样清缓存/报成功，就是「点了没反应」的那种失效
                                st.session_state.pop(f"_nv_del_{_cid}", None)
                                st.session_state["_nv_status_msg"] = (
                                    f"⚠️ 「{_name}」没移除成功（网络或权限问题），"
                                    "重新打开页面再试一次")
                            st.rerun()


# ============================================================
# Tab 4: 筛选设置
# ============================================================

with tab_settings:
    st.markdown("### 筛选设置")
    if st.session_state.user_name:
        st.caption(f"当前编辑的是「{st.session_state.user_name}」的个人标准，不影响其他成员")
    else:
        st.caption("⚠️ 请先在左侧选好名字，设置才能保存到你个人")
    st.markdown("")

    config = st.session_state.config

    with st.form("settings_form", clear_on_submit=False):
        # 基础参数
        st.markdown("#### 📐 基础参数")
        col_p1, col_p2, col_p3 = st.columns(3)
        with col_p1:
            new_min = st.number_input("最小订阅量", value=config["min_subs"], step=500)
        with col_p2:
            new_max = st.number_input("最大订阅量", value=config["max_subs"], step=5000)
        with col_p3:
            new_days = st.number_input("活跃天数（近N天有更新）", value=config["days_active"], step=7)

        new_threshold = st.slider("评分阈值（低于此分不展示）", 0, 100, config["score_threshold"], step=5)

        # 挖掘强度（第二期：决定一次能挖多少人）
        st.markdown("")
        st.markdown("#### ⚡ 挖掘强度（决定一次能挖多少人）")
        if config.get("_mining_reset"):
            st.caption("🔄 检测到你的档案还存着「有同族变体」那版的挖掘设置，已按恢复后的老口径重置："
                       "只搜视频 · 每词 200 条（4页）。想改就调下面两个旋钮，点保存后本提示消失。")
        _RPK_LABELS = ["50 条（1页）", "100 条（2页）", "200 条（4页，推荐）", "300 条（6页）", "500 条（10页，吃配额）"]
        _RPK_VALUES = {"50 条（1页）": 50, "100 条（2页）": 100, "200 条（4页，推荐）": 200,
                       "300 条（6页）": 300, "500 条（10页，吃配额）": 500}
        _rpk_now = int(config.get("results_per_keyword", 200))
        _rpk_idx = list(_RPK_VALUES.values()).index(_rpk_now) if _rpk_now in _RPK_VALUES.values() else 2
        rpk_label = st.selectbox(
            "每个关键词抓多少候选视频",
            _RPK_LABELS, index=_rpk_idx,
            help="YouTube 每页固定 50 条、每页 100 配额：选 100 条就是翻 2 页，数量翻倍，配额也翻倍。"
                 "页数是唯一扩量旋钮——翻得越深，YouTube 排序越靠后，质量会递减，建议 2-4 页",
        )
        new_results_per_keyword = _RPK_VALUES[rpk_label]

        new_shorts_mode = st.toggle(
            "Shorts 专项搜索", value=bool(config.get("shorts_mode", True)),
            help="额外搜一遍短视频，专捞只做 Shorts 的小博主（每个关键词 +100 配额）",
        )
        new_dual_order = st.toggle(
            "双排序搜索（时间＋相关性各搜一遍）", value=bool(config.get("dual_order", True)),
            help="同一个词按两种排序各搜一遍，能挖到更多不同类型的频道（每个关键词 +100 配额）",
        )
        new_window = st.number_input(
            "搜索时间窗（近N天发布的视频）", min_value=7, max_value=365,
            value=int(config.get("window_days", 90)), step=30,
            help="窗口越大挖到的人越多，不额外花配额。90天=只看最近三个月更新的",
        )
        # 召回方式（只用你输入的搜索词；要更多结果就调页数）
        st.markdown("")
        st.markdown("#### 🎯 召回方式（只搜你输入的那个词，不自动扩展同族词）")
        _RM_LABELS = [
            "只搜视频（老口径：视频标题带词就算，昵称是人名的达人也能挖到）",
            "只搜频道（看频道名/简介，最省；但昵称带词的排最前，人名号会漏）",
            "频道搜索 ＋ 视频搜索（两种都撒，配额花两份）",
        ]
        _RM_VALUES = {"video": _RM_LABELS[0], "channel": _RM_LABELS[1], "both": _RM_LABELS[2]}
        _rm_now = _RM_VALUES.get(str(config.get("recall_mode", "video")), _RM_LABELS[0])
        rm_label = st.selectbox(
            "怎么搜", _RM_LABELS, index=_RM_LABELS.index(_rm_now),
            help="搜视频＝问 YouTube「最近谁发过标题带这个词的视频」，昵称是人名也能进来；"
                 "顺带提一句的跑题号会混进来，靠下面两道闸门筛。"
                 "搜频道＝问「哪些频道名/简介本身带这个词」，最省，但频道搜索会把"
                 "「昵称含关键词」的排最前——真人达人多用人名做昵称，会整批漏掉，"
                 "挖出来就显得「只有昵称带词的」",
        )
        new_recall_mode = next(k for k, v in _RM_VALUES.items() if v == rm_label)
        new_channel_results = st.number_input(
            "频道搜索抓几个（一页最多 50）", min_value=10, max_value=500,
            value=int(config.get("channel_results", 50)), step=10,
            help="只有选「只搜频道／频道＋视频」时才用到。50 个＝1 页＝100 配额，100＝2 页＝200，以此类推。"
                 "注意：频道搜索会把「昵称带这个词」的排最前，翻太深全是这类",
        )

        # 精度闸门（0 配额）
        st.markdown("")
        st.markdown("#### 🚧 精度闸门（0 配额，在花钱验证之前先筛一轮）")
        st.caption("这两道闸门用的是搜索**已经付费带回来**的文本（频道名＋简介＋视频标题），"
                   "不额外花任何配额，还能省下被淘汰频道的验证开销（2 配额/个）。"
                   "全部关掉＝行为与旧版完全一致。")
        new_vertical_gate = st.toggle(
            "垂类闸门：淘汰跑题号", value=bool(config.get("vertical_gate", True)),
            help="频道名和简介里一个垂类词都没有（含同族说法，如 운동화→스니커즈/러닝화/나이키/뉴발란스）、"
                 "又只靠一条视频蹭进来的，判为跑题号淘汰。专治「搜运动鞋出来一堆银发健康号」",
        )
        new_shop_gate = st.toggle(
            "店铺闸门：淘汰带货号／直播带货号", value=bool(config.get("shop_gate", True)),
            help="命中 ≥2 个韩语电商直播特征词（라이브쇼핑／착샷／초특가／1+1／무배／스마트스토어…）"
                 "且达人特征词 ≤1 个 → 淘汰。拿不准的只打标记、不淘汰",
        )

        _probe_cfg = {
            "results_per_keyword": new_results_per_keyword,
            "shorts_mode": new_shorts_mode,
            "dual_order": new_dual_order,
            "recall_mode": new_recall_mode,
            "channel_results": new_channel_results,
        }
        _cost_hint = estimate_search_cost(_probe_cfg)
        st.caption(f"💸 每个搜索词约 **{_cost_hint} 配额**（只搜你输入的那个词）"
                   f"｜不含验证（每频道约 2-3）· 每天免费 10,000")

        # 评分权重（第二期：四维加权，种草关键词退役）
        st.markdown("")
        st.markdown("#### ⚖️ 评分权重（总分100）")
        if ai_ready():
            _light = ("" if AI_CLASSIFY_MODEL == DASHSCOPE_MODEL
                      else f"，判定用 {AI_CLASSIFY_MODEL}（更快）")
            st.caption(f"🤖 AI分析已配置（写信用 {DASHSCOPE_MODEL}{_light}，{AI_CONCURRENCY} 路并发）："
                       "挖掘完成后自动判定垂类、打相关度、出标签")
        else:
            st.caption("🤖 AI分析未配置：挖掘照常可用，垂类相关度按中性50分计")
        weights = {**DEFAULT_CONFIG["weights"], **config.get("weights", {})}
        col_w1, col_w2 = st.columns(2)
        with col_w1:
            w_rel = st.slider("垂类相关度（AI判定）", 0, 60, weights.get("relevance", 50),
                              help="AI 看博主内容跟我们货品的契合度。这一维占大头，最高可调到60")
            w_data = st.slider("数据健康度", 0, 40, weights.get("data_health", 20),
                               help="播/订比（按近10条中位数算，不怕爆款拉飞）")
        with col_w2:
            w_freq = st.slider("活跃度（更新频率）", 0, 40, weights.get("frequency", 15),
                               help="近30天更新条数，≥4条拿满")
            w_comm = st.slider("商业化历史", 0, 40, weights.get("commercial", 15),
                               help="有没有接过广告/带过货。小博主普遍为0，权重别太高")

        st.caption(f"四个权重相加建议 = 100（点「保存」时会校验，当前显示值为上次保存的设置）")

        new_ai_gate = st.slider(
            "AI相关度红线（低于此分进待定区）", 0, 80,
            int(config.get("ai_min_relevance", 40)), step=5,
            help="AI 判定相关度低于这条线的博主不进主列表，收进待定区人工翻（防挖偏的小保险）。拖到 0 = 关闭这条线",
        )

        # 去重规则
        st.markdown("")
        st.markdown("#### 🔁 去重规则（多少天后重新出现）")
        st.caption("搜索时自动躲开这些状态的博主；-1 = 永久屏蔽")
        rules = config["dedup_rules"]
        col_d1, col_d2, col_d3 = st.columns(3)
        with col_d1:
            d_email = st.number_input("已发邮件（天）", value=rules["emailed_days"], step=1,
                                      help="发过邮件的博主，过这么多天后搜索才会再推给你")
        with col_d2:
            d_discover = st.number_input("新发现（天）", value=rules["discovered_days"], step=1,
                                         help="已入库但还没发邮件的博主，过这么多天后再推")
        with col_d3:
            d_reject = st.number_input("已拒绝（天）", value=rules["rejected_days"], step=1,
                                       help="被拒绝的博主，过这么多天后给二次机会")
        col_d4, col_d5, col_d6 = st.columns(3)
        with col_d4:
            d_elim = st.number_input("已淘汰（天）", value=rules["eliminated_days"], step=1,
                                     help="点「淘汰」的博主，过这么多天后重新出现；-1 = 永久不再出现")
        with col_d5:
            d_onboard = st.number_input("已引入（天）", value=rules["onboarded_days"], step=1,
                                        help="已合作引入的博主；默认 -1 永久屏蔽（避免重复挖自己人）")

        # 保存按钮
        st.markdown("")
        if st.form_submit_button("💾 保存我的设置", use_container_width=True):
            st.session_state.config = {
                "min_subs": new_min,
                "max_subs": new_max,
                "days_active": new_days,
                "score_threshold": new_threshold,
                # 挖掘强度（第二期新增）
                "results_per_keyword": new_results_per_keyword,
                "shorts_mode": new_shorts_mode,
                "dual_order": new_dual_order,
                "window_days": new_window,
                # 召回方式 + 精度闸门
                "recall_mode": new_recall_mode,
                "channel_results": new_channel_results,
                "vertical_gate": new_vertical_gate,
                "shop_gate": new_shop_gate,
                "weights": {
                    "relevance": w_rel, "data_health": w_data,
                    "frequency": w_freq, "commercial": w_comm,
                },
                "ai_min_relevance": new_ai_gate,
                "dedup_rules": {
                    "onboarded_days": d_onboard,
                    "rejected_days": d_reject,
                    "emailed_days": d_email, "discovered_days": d_discover,
                    "eliminated_days": d_elim,
                },
                # BD邮件身份在左侧身份栏维护，这里原样保留，避免保存评分设置时丢失
                "sender_name": st.session_state.config.get("sender_name", ""),
                "kkt_id": st.session_state.config.get("kkt_id", ""),
                # 网红库显示模式（卡片/列表）也原样保留
                "view_mode": st.session_state.config.get("view_mode", "card"),
            }
            # 持久化到数据库（下次打开还是你的设置）
            _db_save = get_db()
            if _db_save and st.session_state.user_name:
                ok = _db_save.save_user_settings(st.session_state.user_name, st.session_state.config)
                if ok:
                    st.success(f"✅ 设置已保存到「{st.session_state.user_name}」的个人档案，下次打开自动加载")
                else:
                    st.warning("⚠️ 本次生效，但未能存入数据库（刷新后会恢复默认）")
            elif not st.session_state.user_name:
                st.warning("⚠️ 请先在左侧选好你的名字，才能保存个人设置")
            else:
                st.success("✅ 设置已保存（本地模式，刷新后恢复默认）")
            # 表单内权重提示滞后于拖动，提交时兜底校验一次
            _tw = w_rel + w_data + w_freq + w_comm
            if _tw != 100:
                st.warning(f"⚠️ 权重总和 = {_tw}（建议调整为100），已按当前值保存")

    # 关键词库（可增删 · 全队共享）
    st.markdown("")
    st.markdown("#### 📝 预置关键词库")
    st.caption("➕➖ 随时增删，改动存进公共库，全队 10 个人同步共享")
    db_kw = get_db()
    for cat, kws in KW_LIB.items():
        with st.expander(f"{cat}（{len(kws)}个）"):
            for kw in kws:
                c_del, c_kw = st.columns([0.4, 9.6])
                with c_del:
                    if st.button("×", key=f"kwdel_{cat}_{kw}", type="primary",
                                 help=f"删除「{kw}」"):
                        if db_kw and db_kw.delete_keyword(cat, kw):
                            st.rerun()
                with c_kw:
                    st.caption(f"• {kw}")
            st.markdown("")
            c_in, c_btn = st.columns([4, 1])
            with c_in:
                new_kw = st.text_input(
                    "新关键词", key=f"kwnew_{cat}",
                    placeholder="输入新关键词…", label_visibility="collapsed",
                )
            with c_btn:
                if st.button("➕ 添加", key=f"kwadd_{cat}", use_container_width=True):
                    if new_kw.strip():
                        if db_kw and db_kw.add_keyword(cat, new_kw.strip()):
                            st.rerun()
