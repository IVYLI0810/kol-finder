# -*- coding: utf-8 -*-
"""
🕳️ 零配额挖掘 tab（多人复用版）

和「🔎 搜索挖掘」并存：那边一行没改，这边任何失败都不影响它。
流程：搜索页召回 → 频道 RSS 体检 → 四道免费闸门（订阅/活跃/韩文/店铺）→ 勾选入库。
只有最后「入库」那一步花 YouTube 配额（2 units/个，和批量导入同一套 verify）。

防封号：抓取节奏、缓存、熔断都在 discovery.py 的 get() 里；这里再加两道——
  · 全容器一把运行锁：同一时刻只允许一个人在挖，别人排队
  · 两次挖掘之间强制冷却：多人同时点也不会把 YouTube 打爆
"""
import concurrent.futures as cf
import csv
import io
import os
import re
import time
from contextlib import redirect_stdout

import pandas as pd
import streamlit as st

import discovery as D

RUN_COOLDOWN = int(os.environ.get("KF_RUN_COOLDOWN", 300))   # 两次挖掘最小间隔（秒）
LOCK_MAX_AGE = 900                                           # 运行锁最长占用（秒）


@st.cache_resource
def _shared():
    """跨 session 共享的运行状态（同一容器内所有小二共用一把锁）"""
    return {"busy_since": 0.0, "last_done": 0.0, "who": "", "runs": 0}


def _lock_free(s):
    return not s["busy_since"] or (time.time() - s["busy_since"]) > LOCK_MAX_AGE


def _acquire(s, who):
    if not _lock_free(s):
        return False, f"{s['who']} 正在挖（已跑 {int(time.time() - s['busy_since'])} 秒），稍后再试"
    wait = RUN_COOLDOWN - (time.time() - s["last_done"])
    if s["last_done"] and wait > 0:
        return False, f"距上次挖掘太近，冷却中（还剩 {int(wait)} 秒）"
    s["busy_since"], s["who"] = time.time(), who
    return True, ""


def _release(s):
    s["busy_since"], s["last_done"], s["runs"] = 0.0, time.time(), s["runs"] + 1


def _banner(s):
    trip, left, why = D.breaker_status()
    fs = D.fetch_stats()
    if trip:
        st.error(f"⛔ 抓取已熔断（{why or '原因未知'}），剩 {left // 60} 分钟自动恢复。"
                 f"熔断期间一个请求都不发——这是防封号设计。请改用「🔎 搜索挖掘」。")
        if st.button("我已确认网络恢复，手动解除熔断", key="disc_reset"):
            D.reset_breaker()
            st.rerun()
        return False
    st.caption(f"抓取状态：正常｜本容器累计实发 {fs['reqs']} 次、命中缓存 {fs['hits']} 次、"
               f"已完成 {s['runs']} 轮挖掘")
    return True


def _run(words, vmap, rounds, pause, max_pages, seen, cfg, use_ai, rss_limit, subs_limit):
    """完整跑一遍（所有 print 由调用方重定向进日志）。返回 (kept, dropped, 召回数)"""
    pool = D.recall(words, vmap, rounds, pause, max_pages)
    for v in pool.values():
        v["roots"] = D.roots_for(v["kw"])
    fresh = {c: v for c, v in pool.items() if c not in seen}
    print(f"[L1] 召回 {len(pool)} 个频道，其中已见过 {len(pool) - len(fresh)} 个 → 待体检 {len(fresh)}")

    ids = list(fresh)[:rss_limit]
    if len(fresh) > rss_limit:
        print(f"[L2] 待体检超过上限 {rss_limit}，本轮只体检前 {rss_limit} 个（剩下的下轮再挖）")
    with cf.ThreadPoolExecutor(3) as ex:
        feeds = dict(zip(ids, ex.map(D.rss, ids)))
    print(f"[L2] 拿到 feed：{sum(1 for v in feeds.values() if v)}/{len(ids)}")

    cfg["defer_subs"] = True
    first = {c: D.gate(c, fresh[c], feeds.get(c), cfg) for c in ids}
    need = [c for c, (ok, _, _) in first.items() if ok and fresh[c].get("subs") is None][:subs_limit]
    if need:
        with cf.ThreadPoolExecutor(3) as ex:
            filled = dict(zip(need, ex.map(D.subs_from_page, need)))
        print(f"[L3b] 频道主页补订阅数：{sum(1 for v in filled.values() if v)}/{len(need)}")
        for c, sv in filled.items():
            if sv is not None:
                fresh[c]["subs"] = sv

    kept, dropped = [], []
    for cid in ids:
        info, f = fresh[cid], feeds.get(cid) or {}
        ok, why, flags = D.gate(cid, info, feeds.get(cid), cfg)
        row = {"channel_id": cid, "name": info["name"] or f.get("name") or "(无名)",
               "subs": info["subs"], "age": f.get("age"),
               "kw": "|".join(sorted(info["kw"])), "src": "+".join(sorted(info["src"])),
               "ai_kind": "", "ai_conf": "", "flags": ",".join(flags), "why": why,
               "sample_titles": (f.get("titles") or info["page_titles"])[:3]}
        (kept if ok else dropped).append(row)

    if use_ai and kept:
        ai = D.ai_identity(kept)
        hard, shops = [], []
        for r in kept:
            kind, conf = ai.get(r["channel_id"], ("", 0))
            r["ai_kind"], r["ai_conf"] = kind, conf or ""
            sh = fresh.get(r["channel_id"], {}).get("shop_hits", 0)
            if "店" in kind and conf >= 70:
                if sh >= 2 or (conf >= 90 and sh >= 1):
                    r["why"] = f"AI 判店铺（{conf}）+ 关键词命中 {sh} 个"
                    shops.append(r)
                else:
                    r["flags"] = (r["flags"] + "," if r["flags"] else "") + f"AI判店铺{conf}（需人看）"
                    hard.append(r)
            else:
                hard.append(r)
        kept, dropped = hard, dropped + shops
        print(f"[L4] AI 判身份 {len(hard) + len(shops)} 个，判为店铺并淘汰 {len(shops)} 个")

    kept.sort(key=lambda r: (r["age"] if r["age"] is not None else 999, -(r["subs"] or 0)))
    return kept, dropped, len(pool)


def _to_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["频道ID", "频道名", "订阅数", "末更天数", "命中词", "来源",
                "AI判定", "AI置信", "备注", "淘汰原因", "频道链接", "标题样本"])
    for r in rows:
        w.writerow([r["channel_id"], r["name"], r["subs"], r["age"], r["kw"], r["src"],
                    r["ai_kind"], r["ai_conf"], r["flags"], r["why"],
                    f"https://www.youtube.com/channel/{r['channel_id']}",
                    " / ".join(r["sample_titles"])])
    return buf.getvalue().encode("utf-8-sig")


def _import(picked, kept):
    by_name = {f"{r['name']}（{r['subs'] or '?'}｜{r['age']}天）": r for r in kept}
    rows = [by_name[n] for n in picked if n in by_name]
    if not rows:
        st.warning("没勾选任何频道")
        return
    if not st.session_state.get("api_key"):
        st.error("入库需要 YouTube API Key（左侧填）——挖掘本身不需要，入库要 verify")
        return
    links = [f"https://www.youtube.com/channel/{r['channel_id']}" for r in rows]
    db = st.session_state.get("db")
    if db is None and st.session_state.get("supabase_url") and st.session_state.get("supabase_key"):
        try:                                    # 没进过「网红库」tab 时自己连一次
            from database import InfluencerDB
            db = InfluencerDB(st.session_state["supabase_url"], st.session_state["supabase_key"])
            st.session_state["db"] = db
        except Exception:                       # noqa: BLE001
            db = None
    if db is None:
        st.warning("连不上公共库。改用「📥 批量导入」，把下面这些链接粘进去即可：")
        st.code("\n".join(links))
        return
    with st.spinner(f"入库 {len(links)} 个（verify + 补全播放/邮箱/评分/AI 垂类，稍等）…"):
        res = db.import_existing(links, st.session_state["api_key"], st.session_state["quota"],
                                 status="待联系",
                                 imported_by=st.session_state.get("user_name") or "",
                                 update_existing=False)
    st.success(f"✅ 新增 {res['success']}，跳过（已存在）{res['skipped']}，失败 {res['failed']}"
               f"｜这一步花了约 {2 * len(links)} units")
    if res.get("failed_lines"):
        st.write("失败行：", res["failed_lines"])


def render():
    st.markdown("### 🕳️ 零配额挖掘（扩量 + 精准）")
    st.caption("不花搜索配额：搜索页召回 → 频道 RSS 体检 → 订阅/活跃/韩文/店铺四道免费闸门。"
               "只有勾选入库的频道才花 2 units/个做 verify，和「📥 批量导入」同一套流程。")

    s = _shared()
    if not _lock_free(s):
        st.warning(f"⏳ {s['who']} 正在挖（已跑 {int(time.time() - s['busy_since'])} 秒）。"
                   f"同一时刻只允许一个人抓 YouTube——防封号设计，等 TA 跑完再点。")
        return
    if not _banner(s):
        return

    with st.form("disc_form"):
        c1, c2 = st.columns(2)
        with c1:
            words_raw = st.text_input("母词（逗号分隔，韩语）", value="네일, 운동화",
                                      help="每个母词自动挂变体后缀：变体越多召回越多、耗时越长")
            rounds = st.slider("每个母词挂几个变体", 0, 5, 2, help="0=只用母词；2≈9 页")
            max_pages = st.slider("抓取页数上限（防封号）", 6, 36, 12, step=3)
            rss_limit = st.slider("最多体检几个频道", 30, 300, 120, step=30)
        with c2:
            smin = st.number_input("订阅下限", 0, 1000000, 3000, step=500)
            smax = st.number_input("订阅上限", 0, 5000000, 50000, step=5000)
            active = st.number_input("最近 N 天有更新才算活", 1, 365, 30)
            use_ai = st.checkbox("加一道 AI 判「达人 or 店铺」（花少量 token）", value=True)
            dedupe = st.checkbox("排除网红库里已有的频道", value=True)
        variants_raw = st.text_input("额外变体（可选）", value="",
                                     placeholder="词=变体1|变体2;词2=变体3   例：네일=네일샵|젤네일")
        go = st.form_submit_button("🕳️ 开始零配额挖掘", use_container_width=True)

    if not go:
        st.info("这条路线抓的是 YouTube 网页，云端出口 IP 有可能被拦。跑一次看日志："
                "如果出现 403/网络失败并触发熔断，说明这个网络走不通，继续用「🔎 搜索挖掘」即可。")
        return

    words = [w.strip() for w in words_raw.split(",") if w.strip()]
    if not words:
        st.warning("先填母词")
        return
    vmap = {}
    for chunk in variants_raw.split(";"):
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            vmap[k.strip()] = [x.strip() for x in v.split("|") if x.strip()]

    who = st.session_state.get("user_name") or "未登录"
    got, why = _acquire(s, who)
    if not got:
        st.warning("⏳ " + why)
        return

    seen = set()
    if dedupe and st.session_state.get("supabase_url") and st.session_state.get("supabase_key"):
        seen = D.load_seen_supabase(st.session_state["supabase_url"], st.session_state["supabase_key"])
    cfg = {"subs_min": int(smin), "subs_max": int(smax), "active_days": int(active),
           "strict_root": True, "drop_nosubs": False}
    est = int(max_pages * 1.8 + rss_limit * 1.4 + 40 * 1.4)

    log = io.StringIO()
    t0 = time.time()
    try:
        with st.status(f"零配额挖掘中（预计 {est // 60} 分 {est % 60} 秒，别关页面）…",
                       expanded=True) as box:
            with redirect_stdout(log):
                kept, dropped, pool_n = _run(words, vmap, rounds, 0.6, max_pages, seen, cfg,
                                             use_ai, int(rss_limit), 40)
            box.update(label=f"完成：通过 {len(kept)} ／ 淘汰 {len(dropped)}"
                             f"（召回 {pool_n}，耗时 {int(time.time() - t0)} 秒）", state="complete")
    except Exception as e:                                    # noqa: BLE001
        st.error(f"挖掘中断：{e.__class__.__name__}: {e}")
        st.code(log.getvalue()[-2000:] or "(无日志)")
        return
    finally:
        _release(s)

    trip, left, why_b = D.breaker_status()
    if trip:
        st.error(f"⛔ 本轮触发熔断（{why_b}）：这个网络抓 YouTube 被拦。已自动停止一切抓取，"
                 f"{left // 60} 分钟后才恢复。请改用「🔎 搜索挖掘」。")
    st.session_state["disc_kept"] = kept
    st.session_state["disc_dropped"] = dropped
    st.session_state["disc_log"] = log.getvalue()
    _render_results()


def _render_results():
    kept = st.session_state.get("disc_kept") or []
    dropped = st.session_state.get("disc_dropped") or []
    log = st.session_state.get("disc_log") or ""

    st.markdown("---")
    st.markdown(f"#### 通过 {len(kept)} 个 ／ 淘汰 {len(dropped)} 个｜YouTube API 消耗 0 units")
    if not kept:
        st.info("没有通过的候选。看下面的淘汰原因分布，多半是母词太窄或订阅区间太严。")
    else:
        st.dataframe(pd.DataFrame([{
            "频道名": r["name"], "订阅": r["subs"] or "?", "末更(天)": r["age"],
            "命中词": r["kw"], "来源": r["src"], "AI判定": r["ai_kind"],
            "备注": r["flags"], "标题样本": " / ".join(r["sample_titles"])[:60],
        } for r in kept]), use_container_width=True, hide_index=True)

        names = [f"{r['name']}（{r['subs'] or '?'}｜{r['age']}天）" for r in kept]
        pick = st.multiselect("勾选要入库的频道（只有这一步花配额：2 units/个）",
                              names, default=names[:min(10, len(names))])
        c1, c2, c3 = st.columns(3)
        with c1:
            st.download_button("⬇️ 完整清单 CSV（含淘汰行与原因）", _to_csv(kept + dropped),
                               file_name="discovery.csv", mime="text/csv")
        with c2:
            st.download_button("⬇️ 链接清单（可粘进批量导入）",
                               "\n".join(f"https://www.youtube.com/channel/{r['channel_id']}"
                                         for r in kept).encode(),
                               file_name="discovery_links.txt", mime="text/plain")
        with c3:
            st.metric("跑题号已拦下", sum(1 for r in dropped if "跑题" in r["why"]))
        if st.button("✅ 把勾选的频道入库（走 verify + AI 评分）", type="primary",
                     use_container_width=True):
            _import(pick, kept)

    with st.expander("淘汰原因分布 + 抓取日志"):
        tally = {}
        for r in dropped:
            k = re.sub(r"\d+", "N", r["why"])[:28] or "未记录"
            tally[k] = tally.get(k, 0) + 1
        for k, v in sorted(tally.items(), key=lambda t: -t[1]):
            st.write(f"{v:>4}  {k}")
        st.code(log[-4000:] or "(无日志)")
