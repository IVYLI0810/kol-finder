#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kol-finder · YTS 履约同步（Phase 1 换库版）

功能等价于原 yts_sync.py，但底层不再翻宜搭（10-20s 慢），
改成读同一个 Supabase 项目的 public.collabs 表 → 数百毫秒返回。
主站"自动标记已引入 / 退出履约 / 补建网红行"三条逻辑保持不变。

需要 kol-finder/database.py 里存在 `InfluencerDB.add_influencer_from_yts(rec)`
（本次改造同时补上，修掉历史遗留 bug）。
"""
import json
import os
import re as _re
import time
from datetime import datetime

import requests


# ---------- 与 kol-bd 同项目 · 与 yts_roster 保持同一份 key ----------
def _supa():
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_ANON_KEY", "")
    if not url or not key:
        try:
            from yida_config_local import SUPABASE_CONFIG as local  # type: ignore
            url = url or local.get("url", "")
            key = key or local.get("key", "")
        except ImportError:
            pass
    if not url:
        url = "https://webjrwzorxxlqrcrrnro.supabase.co"
    if not key:
        key = "sb_publishable_WunuU4P8Vm3TkVN_FraIHA_YPmnYLU9"
    return url.rstrip("/"), key


_SUPA_URL, _SUPA_KEY = _supa()
_H = {"apikey": _SUPA_KEY, "Authorization": f"Bearer {_SUPA_KEY}"}


def set_token(access_token):
    """collabs 表现在也上了门禁：匿名读不到。登录后由 app 注入用户 JWT，
    后续读 collabs 都带这把登录凭证（apikey 仍是公共 key）。"""
    global _H
    if access_token:
        _H = {"apikey": _SUPA_KEY, "Authorization": f"Bearer {access_token}"}


# ---------- 归一化（保留原逻辑）----------
def _norm_refs(*parts):
    refs = set()
    for s in parts:
        if not s:
            continue
        s = str(s).strip().lower()
        if not s:
            continue
        s = _re.sub(r"^https?://", "", s)
        s = _re.sub(r"^www\.", "", s)
        s = s.rstrip("/")
        s = _re.sub(r"^(youtube\.com|youtu\.be)/", "", s)
        m = _re.match(r"^(?:channel/|c/|user/)?(@?[a-z0-9._-]+)$", s)
        if m:
            refs.add(m.group(1).lstrip("@"))
    return refs


# ---------- Supabase 读 collabs ----------
def fetch_all_collabs():
    """拉全表 collabs（含所有月份行 + 裸行），过滤已软删的。
    字段就是代码名，直接给 run_sync 用。"""
    rows, off, limit = [], 0, 500
    while True:
        r = requests.get(f"{_SUPA_URL}/rest/v1/collabs",
                         params={"select": "*",
                                 "deleted": "eq.false",
                                 "order": "channel_id.asc",
                                 "offset": off, "limit": limit},
                         headers=_H, timeout=20)
        r.raise_for_status()
        page = r.json()
        rows.extend(page)
        if len(page) < limit:
            break
        off += limit
    return rows


def is_fulfilled(rec):
    """有归属月份 且 未闭环 → 履约中；与旧版口径一致"""
    pm = str(rec.get("plan_month") or "").strip()
    st = (rec.get("stage") or "").strip()
    return bool(pm) and st != "已完成"


# ---------- 主入口 ----------
def yts_available() -> bool:
    """YTS 同步是否可用（钥匙配上了就可用）。
    app.py 每次打开网红库都会先问这句 —— 之前这个函数漏在这次换库改造里没搬过来，
    调用直接抛 AttributeError 被上层吞掉，导致同步一次都没真正跑过。"""
    return bool(_SUPA_URL and _SUPA_KEY)


def _empty_summary(error: str = "") -> dict:
    """统一的返回结构：调用方永远能拿到这几个 key，不会 KeyError 把页面搞崩。"""
    out = {"marked": 0, "created": 0, "skipped": 0, "ignored": 0,
           "terminated": 0, "recruited": 0, "fulfilled_total": 0}
    if error:
        out["error"] = error
    return out


def run_sync(db) -> dict:
    """被 kol-finder/app.py 每 300s（或按钮触发）调用；
    db = kol-finder database.InfluencerDB 实例（同项目 Supabase）"""
    try:
        collabs = fetch_all_collabs()
    except Exception as e:
        return _empty_summary(f"读取 YTS 合作表失败: {e}")

    ful = [c for c in collabs if is_fulfilled(c)]
    yida_map = {}
    fulfilled_ids = set()
    for c in ful:
        cid = (c.get("channel_id") or "").strip()
        if not cid:
            continue
        yida_map[cid] = c
        fulfilled_ids.add(cid)

    try:
        kol_records = db.get_all(include_deleted=True)
    except Exception as e:
        return _empty_summary(f"读取挖掘站网红库失败: {e}")
    if not kol_records:
        # 空表可能是真没数据，也可能是读取失败被吞成 []（database.get_all 的约定）：
        # 这种情况什么都不写，等下一轮，避免把"读不到"当成"都退出了履约"
        return _empty_summary("挖掘站网红库本轮没读到数据，已跳过")
    kol_map = {(r.get("channel_id") or "").strip(): r for r in kol_records}

    # 建一份"归一化标识 → kol channel_id"倒排，用于兜底匹配（URL 大小写/前缀差异）
    kol_norm_index = {}
    for cid, r in kol_map.items():
        for ref in _norm_refs(cid, r.get("channel_url")):
            kol_norm_index.setdefault(ref, cid)

    marked = created = skipped = ignored = terminated = reverted = recruited = 0
    for cid in fulfilled_ids:
        y = yida_map[cid]
        db_rec = kol_map.get(cid)
        if db_rec is None:
            # 归一化命中：URL/handle 相同但 channel_id 拼写不同 → 用现有那行
            for ref in _norm_refs(y.get("channel_id"), y.get("channel_url")):
                hit = kol_norm_index.get(ref)
                if hit:
                    db_rec = kol_map.get(hit)
                    break
        if db_rec is None:
            # 库内没这条频道 → 从 YTS 补建
            try:
                db.add_influencer_from_yts(y)
                created += 1
            except Exception:
                skipped += 1
            continue

        st = db_rec.get("status") or ""
        if st in ("已拒绝", "已淘汰"):
            ignored += 1
            continue
        if st == "已删除":
            skipped += 1
            continue
        if st in ("新发现", "已发邮件"):
            try:
                # 只数真改成功的：命中 0 行（刚被队友删掉）不能算进"已标记"
                if db.update_status(cid, "已引入"):
                    marked += 1
                else:
                    skipped += 1
            except Exception:
                skipped += 1

    # 曾经是"已引入"但现在不在履约名单里 → 分三种情况，只有一种该退回
    ful_set = fulfilled_ids
    tracked = set()     # YTS 里仍有这条频道、但已不履约
    done_ids = set()    # 合作已完成（stage=已完成）= 成功闭环，不是终止
    for c in collabs:
        cid = (c.get("channel_id") or "").strip()
        if not cid or cid in ful_set:
            continue
        tracked.add(cid)
        if (c.get("stage") or "").strip() == "已完成":
            done_ids.add(cid)
    for cid, r in kol_map.items():
        if (r.get("status") or "") != "已引入":
            continue
        if cid in ful_set or cid in done_ids:
            continue
        # YTS 里根本没有这条频道 = 手动标/批量导入的已引入，无从判断终止，保持不动
        if cid not in tracked:
            continue
        # YTS 还留着这条频道但归属月份被清空 → 合作确实意外终止
        term_note = (f"[{datetime.now().strftime('%m-%d')} YTS退出履约] "
                     f"合作意外终止（YTS同步自动标注）")
        try:
            existing = (r.get("notes") or "")
            if "合作意外终止" not in existing:
                db.update_notes(cid, (existing + "\n" if existing else "") + term_note)
            if db.revert_from_introduced(cid):
                reverted += 1
                terminated += 1
        except Exception:
            pass

    # 3) Phase 2 归属回填：collabs.recruiter（YTS 权威）→ influencers.discovered_by
    #    让挖掘站显示的挖掘人始终跟 YTS 一致（谁最后触达，两边都变谁）。
    by_cid = {}
    for c in collabs:
        cid = (c.get("channel_id") or "").strip()
        if cid:
            by_cid.setdefault(cid, []).append(c)
    recruited = 0
    for cid, rows in by_cid.items():
        cand = [x for x in rows if (x.get("recruiter") or "").strip()]
        if not cand:
            continue
        active = [x for x in cand
                  if (x.get("stage") or "").strip() != "已完成"]
        pick_pool = active or cand
        pick_pool.sort(key=lambda x: str(x.get("plan_month") or "").strip())
        auth_rec = (pick_pool[-1].get("recruiter") or "").strip()
        kol = kol_map.get(cid)
        if kol and (kol.get("discovered_by") or "").strip() != auth_rec:
            try:
                if db.set_discovered_by(cid, auth_rec):
                    recruited += 1
            except Exception:
                pass

    out = _empty_summary()
    out.update({"marked": marked, "created": created, "skipped": skipped,
                "ignored": ignored, "terminated": terminated, "reverted": reverted,
                "recruited": recruited, "fulfilled_total": len(ful)})
    return out


# ---------- 兼容老 API（app.py 有 from yts_sync import YTSReader 之类调用时兜底）----------
class YTSReader:
    """旧 API 占位。新代码用 fetch_all_collabs()。"""

    def __init__(self, *a, **k):
        pass

    def fetch_all(self):
        return fetch_all_collabs()


if __name__ == "__main__":
    import database as D
    url, key = _supa()
    db = D.InfluencerDB(url, key)
    print(json.dumps(run_sync(db), ensure_ascii=False, indent=1))
