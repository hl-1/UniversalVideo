from backend.modules.music.preferences import identity
from backend.modules.music.preferences.affinity import BASIC_FEATURES, artist_preferences, similarity, evaluate
from . import policy

def score(track, profile, intent):
    result = evaluate(track, profile, intent, requirements=True)
    return result if result is not None and result['match_score'] >= policy.MIN_SCORE else None


def select(tracks, target=policy.TARGET, exploration=.2, familiar_artists=(), exposure=None, retained=()):
    exposure=exposure or {}
    remaining=list(tracks); selected=[]; artists={}; recordings=set(); works=set()
    familiar={name for credit in familiar_artists for name in identity.artist_members(credit)
        if not isinstance(familiar_artists,dict) or familiar_artists[credit]>0}
    individual_exposure={}
    for credit,count in exposure.items():
        for name in identity.artist_members(credit):
            individual_exposure[name]=individual_exposure.get(name,0)+count
    def recording(t): return t.get('_recording_group',t['recording_key'])
    def artist(t): return identity.artist_members(t.get('artist',''))
    def novel(t): return bool(artist(t)) and not artist(t)&familiar
    def eligible(t):
        return (all(artists.get(name,0)<2 for name in artist(t)) and recording(t) not in recordings
            and (not t['work_key'] or t['work_key'] not in works)
            and not any(identity.same_recording(t,other) for other in selected))
    def append(track):
        selected.append(track)
        for name in artist(track): artists[name]=artists.get(name,0)+1
        recordings.add(recording(track));works.add(track['work_key'])
    for track in retained:
        if len(selected)<target and eligible(track):
            append(track|{'selection':track['selection']|{'exploration':novel(track)}})
    while remaining and len(selected)<target:
        choices=[t for t in remaining if eligible(t)]
        if not choices: break
        previous=artist(selected[-1]) if selected else frozenset()
        alternating=[t for t in choices if not artist(t)&previous]
        if alternating: choices=alternating
        exploration_slot=sum(novel(t) for t in selected)<round(target*exploration)
        unfamiliar=[t for t in choices if novel(t)]
        if exploration_slot and unfamiliar: choices=unfamiliar
        chosen=max(choices,key=lambda t:t['selection']['match_score']-.15*max((artists.get(name,0) for name in artist(t)),default=0)
                   -.2*bool(previous&artist(t))-.02*min(5,max((individual_exposure.get(name,0) for name in artist(t)),default=0))
                   +.01*t['selection'].get('agent_order_bonus',0))
        chosen['selection']['exploration']=novel(chosen)
        remaining.remove(chosen); append(chosen)
    return selected


def selectable_count(tracks):
    """Count usable reserves as complete six-song batches plus the next partial batch."""
    from . import identity
    remaining=[track|{'selection':dict(track['selection'])} for track in tracks]
    count=0
    while remaining:
        selected=select(remaining)
        count+=len(selected)
        if len(selected)<policy.TARGET:
            break
        recordings={track.get('_recording_group',track['recording_key']) for track in selected}
        works={track['work_key'] for track in selected if track['work_key']}
        remaining=[track for track in remaining
            if track.get('_recording_group',track['recording_key']) not in recordings
            and (not track['work_key'] or track['work_key'] not in works)
            and not any(identity.same_recording(track,other) for other in selected)]
    return count
