"""User-scoped preference persistence; writes join the initiating transaction."""
import json
import time
import uuid
import logging
from fastapi import HTTPException
from backend.modules.music import library
from backend.modules.music.agent import store as runs
from . import identity, policy
from .models import Settings
logger = logging.getLogger('videodream.music-preferences')

def decoded(value):
    return json.loads(value) if isinstance(value, str) else value


def lock_user(cursor, uid):
    cursor.execute('SELECT id FROM users WHERE id=%s FOR UPDATE', (uid,))


def profile(cursor, uid):
    now = time.time()
    cursor.execute('''INSERT IGNORE INTO music_discovery_profiles
        (user_id,profile_version,settings,long_term,short_term,created_at,updated_at)
        VALUES (%s,%s,%s,'{}','{}',%s,%s)''', (uid,policy.VERSION,runs.encode(Settings().model_dump()),now,now))
    cursor.execute('SELECT * FROM music_discovery_profiles WHERE user_id=%s', (uid,))
    row = cursor.fetchone()
    row = row | {k:decoded(row[k]) for k in ('settings','long_term','short_term')}
    row['settings'] = Settings().model_dump() | row['settings']
    row['agent_state'] = decoded(row.get('agent_state')) or {'schema_version': 1, 'items': [], 'hypotheses': [], 'summary': ''}
    return row


def invalidate(cursor, uid, evidence=True, control=False):
    profile(cursor, uid)
    cursor.execute('''UPDATE music_discovery_profiles SET revision=revision+1,
        evidence_revision=evidence_revision+%s,control_revision=control_revision+%s,
        next_review_at=COALESCE(next_review_at,%s),updated_at=%s WHERE user_id=%s''',
        (int(evidence),int(control),time.time(),time.time(),uid))


def blocked(cursor, uid, recording, work, now=None, identities=None):
    now = now or time.time()
    recordings = (identities or identity.catalog(cursor,uid)).aliases(recording)
    cursor.execute('''SELECT 1 FROM music_discovery_feedback WHERE user_id=%s AND revoked_at IS NULL
        AND (expires_at IS NULL OR expires_at>%s)
        AND ((scope='recording' AND target_key IN ('''+','.join(['%s']*len(recordings))+'''))
        OR (scope='work' AND target_key=%s)) LIMIT 1''', (uid,now,*recordings,work))
    return bool(cursor.fetchone())


def feedback(cursor, uid, payload, revoke=False):
    lock_user(cursor,uid)
    cursor.execute('SELECT * FROM music_discovery_identities WHERE user_id=%s AND track_key=%s',(uid,payload.track_key))
    ident=cursor.fetchone()
    if payload.track is not None:
        library.save_track(cursor,payload.track)
        candidate=identity.ensure(cursor,uid,payload.track.model_dump())
        if candidate['track_key'] != payload.track_key:
            raise HTTPException(422,'歌曲标识与反馈歌曲不一致')
        ident=candidate
    if not ident:
        raise HTTPException(404,'歌曲身份不存在')
    scope='work' if payload.scope=='work' and ident['work_key'] else 'recording'
    target=ident[scope+'_key']
    now=time.time()
    expiry=now+90*86400 if payload.reason=='fatigue' else policy.day_end(now) if payload.reason=='today' else None
    event=str(uuid.uuid4())
    if revoke and scope=='recording':
        aliases=identity.catalog(cursor,uid).aliases(target)
        cursor.execute('''UPDATE music_discovery_feedback SET revoked_at=%s,updated_at=%s,revision=revision+1
            WHERE user_id=%s AND scope='recording' AND reason=%s AND target_key IN ('''+','.join(['%s']*len(aliases))+')',
            (now,now,uid,payload.reason,*aliases))
    cursor.execute('''INSERT INTO music_discovery_feedback
        (user_id,scope,target_key,reason,note,expires_at,revoked_at,source_event_id,created_at,updated_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE note=VALUES(note),
        expires_at=VALUES(expires_at),revoked_at=VALUES(revoked_at),source_event_id=VALUES(source_event_id),
        revision=revision+1,updated_at=VALUES(updated_at)''',
        (uid,scope,target,payload.reason,payload.note,expiry,now if revoke else None,event,now,now))
    cursor.execute('''INSERT INTO music_discovery_events
        (user_id,event_id,track_key,event_type,origin,payload,occurred_at,received_at)
        VALUES (%s,%s,%s,%s,'server',%s,%s,%s)''',
        (uid,event,payload.track_key,'feedback_revoke' if revoke else 'feedback_set',runs.encode(payload.model_dump(exclude={'track'})),now,now))
    invalidate(cursor,uid,control=True)
    logger.info('feedback user=%s track=%s reason=%s scope=%s revoked=%s', uid, payload.track_key, payload.reason, scope, revoke)
    return {'scope':scope,'target_key':target,'notice':'作品关系未知，仅作用于已确认录音' if scope!=payload.scope else ''}


def library_signal(cursor, uid, track, kind, result=None):
    """Called inside the initiating library transaction, never for bulk imports."""
    ident=identity.ensure(cursor,uid,track.model_dump())
    now=time.time()
    cursor.execute('''INSERT INTO music_discovery_events
        (user_id,event_id,track_key,event_type,origin,payload,occurred_at,received_at)
        VALUES (%s,%s,%s,%s,'server',%s,%s,%s)''',
        (uid,str(uuid.uuid4()),ident['track_key'],kind,runs.encode({'result':result, 'context':(result or {}).get('context','general')}),now,now))
    invalidate(cursor,uid)
