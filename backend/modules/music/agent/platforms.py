from __future__ import annotations

import re
import threading

from backend.modules.music import sources as music
from backend.modules.music.agent import capabilities, diagnostics, skill, work
from backend.modules.music.agent.faults import SourceFault


def categories():
    return {"providers": [p | {"categories": skill.load()["categories"]["scenes"]} for p in capabilities.public()],
        "version": skill.load()["categories"]["version"]}


def search_playlists(provider, query, page, charge):
    charge(search_rounds=1)
    if provider == "netease":
        data = music._json("https://music.163.com/api/search/get/web", data={"s": query, "type": 1000, "limit": 10, "offset": (page-1)*10}, referer="https://music.163.com/")
        if data.get("code") != 200:
            raise SourceFault("SOURCE_BUSINESS_ERROR", "网易云拒绝歌单搜索请求", business_code=data.get("code"))
        if not isinstance(data.get("result"), dict):
            raise SourceFault("SOURCE_INVALID_RESPONSE", "网易云歌单搜索返回格式异常")
        result = data.get("result") or {}
        if not isinstance(result.get("playlists"), list):
            raise SourceFault("SOURCE_INVALID_RESPONSE", "网易云歌单搜索未返回有效列表")
        rows = [{"provider": provider, "playlist_id": str(p["id"]), "name": music._clean(p["name"]),
                 "description": music._clean(p.get("description", ""))[:500], "count": p.get("trackCount", 0),
                 "thumbnail": p.get("coverImgUrl"), "method": "keyword", "query": query} for p in result.get("playlists", [])]
        return {"playlists": rows, "page": page, "has_more": page*10 < result.get("playlistCount", 0)}
    if provider == "qq":
        data = music._qq_call("search", "music.search.SearchCgiService", "DoSearchForQQMusicDesktop",
                              {"query": query, "num_per_page": 10, "page_num": page, "search_type": 3})
        if data.get("code", 0) != 0:
            raise SourceFault("SOURCE_BUSINESS_ERROR", "QQ 音乐拒绝歌单搜索请求", business_code=data.get("code"))
        result = (data.get("body") or {}).get("songlist") or {}
        if not isinstance(result.get("list"), list):
            raise SourceFault("SOURCE_INVALID_RESPONSE", "QQ 音乐歌单搜索未返回有效列表")
        meta = data.get("meta") or {}
        if not result["list"] and (meta.get("is_filter") == -2 or meta.get("estimate_sum", 0) > 0):
            raise SourceFault("SOURCE_RESULTS_FILTERED", "QQ 音乐歌单接口未提供搜索结果")
        rows = [{"provider": provider, "playlist_id": str(p.get("dissid") or p.get("diss_id")),
                 "name": music._clean(p.get("dissname") or p.get("diss_name")), "description": "",
                 "count": p.get("song_count", 0), "thumbnail": p.get("imgurl"), "method": "keyword", "query": query}
                for p in result.get("list", []) if p.get("dissid") or p.get("diss_id")]
        return {"playlists": rows, "page": page, "has_more": len(rows) == 10}
    if provider == "kugou":
        data = music._json("https://specialsearch.kugou.com/special_search",
                           params={"keyword": query, "page": page, "pagesize": 10}, referer="https://www.kugou.com/")
        if data.get("status") != 1 or data.get("error_code", 0) != 0:
            raise SourceFault("SOURCE_BUSINESS_ERROR", "酷狗拒绝歌单搜索请求", business_code=data.get("error_code"))
        result = data.get("data")
        if not isinstance(result, dict) or not isinstance(result.get("lists"), list):
            raise SourceFault("SOURCE_INVALID_RESPONSE", "酷狗歌单搜索返回格式异常")
        rows = [{"provider": provider, "playlist_id": str(p["specialid"]), "name": music._clean(p.get("specialname")),
                 "description": music._clean(p.get("intro"))[:500], "count": p.get("song_count", 0),
                 "thumbnail": (p.get("img") or "").replace("{size}", "240") or None,
                 "method": "keyword", "query": query} for p in result["lists"]
                if re.fullmatch(r"\d{1,24}", str(p.get("specialid", "")))]
        return {"playlists": rows, "page": page, "has_more": page*10 < (result.get("total") or 0)}
    raise ValueError("此平台不支持歌单检索")


def playlist_candidates(provider, query, page, charge):
    """Reuse normal song search when the Netease/QQ playlist route cannot recall candidates."""
    if provider not in {"netease", "qq"}:
        return search_playlists(provider, query, page, charge)
    cause = None
    try:
        result = search_playlists(provider, query, page, charge)
        if result["playlists"]:
            return result
    except Exception as exc:
        root = diagnostics.unwrap(exc)
        # Authentication, cancellation, model and budget gates retain their stop semantics.
        from fastapi import HTTPException
        from backend.modules.music.agent.faults import ModelFault
        if isinstance(root, (HTTPException, ModelFault)) or getattr(root, "agent_policy_error", False):
            raise root
        cause = diagnostics.classify(root, provider, "search_online_playlists")
    diagnostics.emit("search_online_playlists", "failed" if cause else "empty", provider=provider,
                     query=query, page=page, count=0, error=cause)
    diagnostics.emit("tools", "switching", provider=provider, query=query,
                     message=f"{diagnostics.PROVIDERS[provider]}歌单未返回可用结果，改用单曲搜索")
    # This is a second search, charged before dispatch, with the existing network guard.
    charge(search_rounds=1)
    with diagnostics.span("search_online_tracks", provider=provider, query=query, page=page) as trace:
        tracks = [track.model_dump(exclude={"token"}) for track in music._search(provider, query, page)]
        trace["count"] = len(tracks)
    return {"playlists":[], "tracks":tracks, "page":page, "has_more":len(tracks) == music.SEARCH_PAGE_SIZE,
            "fallback":{"tool":"search_online_tracks", "provider":provider, "query":query, "page":page,
                        "cause":cause or {"code":"SOURCE_EMPTY", "message":"歌单搜索未返回结果", "retryable":True}}}


def playlist_tracks(provider, playlist_id, offset, limit, charge):
    if not re.fullmatch(r"\d{1,24}", playlist_id):
        raise ValueError("歌单 ID 无效")
    if provider == "kugou":
        from backend.modules.music import playlists
        batch = work.current.get()
        data = playlists.read(provider, playlist_id, batch.stopped if batch else threading.Event(),
                              start=offset+1, limit=limit, explicit_range=True)
        metadata, tracks = data["playlist"], data["tracks"]
        next_offset = offset + len(tracks)
        total = metadata["total"]
        return {"tracks": tracks, "offset": offset, "next_offset": next_offset,
                "has_more": bool(tracks) and (next_offset < total if total is not None else len(tracks) == limit),
                "total": total, "coverage": {"returned_by_provider": len(tracks), "playlist_total": total,
                    "truncated_by_provider": not metadata.get("range_complete", False), "warnings": data.get("warnings", [])},
                "playlist": {"name": metadata["name"], "tags": []}}
    if provider == "netease":
        data = music._json("https://music.163.com/api/playlist/detail", params={"id": playlist_id}, referer="https://music.163.com/")
        playlist = data.get("result") or data.get("playlist") or {}
        if not playlist:
            raise RuntimeError("平台未返回歌单，可能需要登录")
        source = playlist.get("tracks") or []
        rows = [music._netease_track(t).model_dump(exclude={"token"}) for t in source[offset:offset+limit]]
        return {"tracks": rows, "offset": offset, "next_offset": offset+len(rows),
                "has_more": offset+len(rows) < len(source), "total": playlist.get("trackCount", len(source)),
                "coverage": {"returned_by_provider": len(source), "playlist_total": playlist.get("trackCount", len(source)),
                             "truncated_by_provider": len(source) < playlist.get("trackCount", len(source))},
                "playlist": {"name": music._clean(playlist.get("name")), "tags": playlist.get("tags") or []}}
    if provider == "qq":
        data = music._json("https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg",
                           params={"type": 1, "json": 1, "utf8": 1, "onlysong": 0, "disstid": playlist_id, "format": "json"}, referer="https://y.qq.com/")
        lists = data.get("cdlist") or []
        if not lists:
            raise RuntimeError("QQ 音乐歌单当前不可访问")
        source = lists[0].get("songlist") or []
        return {"tracks": [music._qq_track(t).model_dump(exclude={"token"}) for t in source[offset:offset+limit]],
                "offset": offset, "next_offset": offset+limit, "has_more": offset+limit < len(source),
                "total": len(source), "coverage": {"returned_by_provider": len(source)},
                "playlist": {"name": music._clean(lists[0].get("dissname")), "tags": []}}
    raise ValueError("此平台不支持歌单曲目")


def track_lyrics(track, charge, check=None):
    from backend.modules.music.lyric_lookup import lookup
    return lookup(track, check=check)
