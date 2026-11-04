"""Public preference snapshots and scene ranking over already acquired evidence."""
import logging
import time
from fastapi import HTTPException
from backend.modules.music.agent.store import encode
from . import affinity, evidence, identity, store
from .models import context_for_scene

logger = logging.getLogger('videodream.music-preferences')
SCORING_VERSION = 'scene-profile-v1'


def read_controls(cursor, uid):
    cursor.execute('''SELECT scope,target_key,expires_at FROM music_discovery_feedback
        WHERE user_id=%s AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>%s)''',(uid,time.time()))
    rows=cursor.fetchall()
    catalog=identity.catalog(cursor,uid)
    return [dict(row, aliases=list(catalog.aliases(row['target_key'])) if row['scope']=='recording' else []) for row in rows]


def snapshot(cursor, uid):
    store.lock_user(cursor,uid)
    p=evidence.build(cursor,uid)
    result={k:p[k] for k in ('revision','agent_revision','control_revision','settings','long_term','short_term','contexts','agent_state','agent_fusion_enabled')}
    result['seeds']=[{k:t[k] for k in ('artist','features') if k in t} for t in p.get('seeds',[])]
    result.update(frozen_at=time.time(), controls=read_controls(cursor,uid), schema_version=1)
    if len(encode(result).encode())>128*1024:
        raise HTTPException(413,'用户偏好快照过大，请整理偏好后重试')
    logger.info('snapshot user=%s revision=%s agent=%s controls=%s',uid,p['revision'],p['agent_revision'],p['control_revision'])
    return result


def rejection(track, profile, context='general'):
    if not profile:
        return None
    ident=track.get('preference_identity',{})
    for item in profile.get('controls',[]):
        if item['expires_at'] is not None and item['expires_at']<=time.time():
            continue
        target=ident.get(item['scope']+'_key')
        if target and (target==item['target_key'] or target in item.get('aliases',[])):
            return '已按你的反馈排除此录音或作品'
    settings=profile.get('control_settings',profile['settings'])
    members=identity.artist_members(track.get('artist',''))
    if any(members & identity.artist_members(name) for name in settings['excluded_artists']):
        return '命中用户画像中的排除歌手'
    values={'artist':track.get('artist','')}|evidence.trusted_features(
        (track.get('analysis') or {}).get('features',{}),(track.get('analysis') or {}).get('evidence',{}))
    for item in settings.get('confirmed_profile_items',[]):
        if item['preference']>=0 or item['scope']=='context' and item.get('context')!=context:
            continue
        value=values.get(item['dimension'])
        matches=(bool(members & identity.artist_members(item['value'])) if item['dimension']=='artist'
                 else item['value'] in [str(v) for v in (value if isinstance(value,list) else [value])])
        if matches:
            return '命中你明确排除的音乐偏好'
    return None


def rank_scene(track, parsed, base, profile):
    """Current request eligibility is decided before affinity contributes any points."""
    context=context_for_scene(parsed.get('scene'))
    reason=rejection(track,profile,context)
    if reason:
        base=base|{'qualified':False,'reasons':list(dict.fromkeys(base['reasons']+[reason]))}
    parts=dict(base['breakdown'])
    # Being downloaded/in a library is not evidence of liking the recording.
    parts.pop('personal',None)
    maximum=100 if parsed.get('scene') is None else 60+(20 if parsed.get('vocals')!='instrumental' else 0)
    if parsed.get('scene')=='游戏' and parsed.get('vocals')!='instrumental': maximum+=15
    if parsed.get('preferred_artists'): maximum=maximum*.8+20
    raw=sum(parts.values()) if base['score'] is not None else None
    normalized=min(1,max(0,raw/maximum)) if raw is not None else None
    match=affinity.evaluate(track,profile,{'context':context})
    weight=min(.2,.2*match['components']['confidence']) if match else 0
    preference=match['match_score'] if match else None
    breakdown={'request':round(100*(1-weight)*normalized,2) if normalized is not None else 0,
               'preference':round(100*weight*preference,2) if preference is not None else 0}
    return base|{'score':round(sum(breakdown.values()),2) if normalized is not None else None,
        'scoring_version':SCORING_VERSION,'base_score':round(100*normalized,2) if normalized is not None else None,
        'base_weight':round(1-weight,4),'breakdown':breakdown,'preference_weight':round(weight,4),
        'preference_score':preference,'profile_revision':profile['revision'],'agent_revision':profile['agent_revision'],
        'control_revision':profile['control_revision'],'evidence_refs':match['evidence_refs'] if match else [],
        'context':context}
