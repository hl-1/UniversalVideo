"""Contracts shared by recommendation, scene playlists and future search ranking."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from backend.modules.music.library import TrackInput

ListeningContext = Literal['general', 'focus', 'commute', 'exercise', 'sleep', 'work', 'game', 'relax', 'love', 'inspire']
SCENE_CONTEXTS = {'工作':'work', '专注':'focus', '睡眠':'sleep', '游戏':'game', '运动':'exercise',
                  '放松':'relax', '情歌':'love', '励志':'inspire'}
def context_for_scene(scene):
    return SCENE_CONTEXTS.get(scene, 'general')

class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)

class Settings(Strict):
    languages: list[str] = Field(default_factory=list, max_length=8)
    excluded_artists: list[str] = Field(default_factory=list, max_length=20)
    seed_track_keys: list[str] = Field(default_factory=list, max_length=10)
    long_term_need: str = Field(default='', max_length=1000)
    exploration: Literal['low', 'balanced', 'high'] = 'balanced'
    profile_learning_enabled: bool = True

    @model_validator(mode='after')
    def bounded(self):
        if any(len(x)>100 for x in self.languages+self.excluded_artists+self.seed_track_keys):
            raise ValueError('偏好项过长')
        return self

class Feedback(Strict):
    track_key: str = Field(pattern=r'^[a-f0-9]{64}$')
    scope: Literal['recording', 'work'] = 'recording'
    reason: Literal['dislike', 'fatigue', 'today']
    note: str = Field(default='', max_length=300)
    track: TrackInput | None = None
    context: ListeningContext = 'general'


class ProfileItem(Strict):
    dimension: Literal['language', 'artist', 'vocal_role', 'moods', 'themes', 'tempo', 'energy', 'style', 'instrument']
    value: str = Field(min_length=1, max_length=100)
    scope: Literal['long_term', 'recent', 'context'] = 'long_term'
    context: ListeningContext = 'general'
    preference: float = Field(ge=-1, le=1)
    evidence_refs: list[str] = Field(default_factory=list, max_length=40)

    @model_validator(mode='after')
    def valid_dimension(self):
        if self.scope == 'context' and self.context == 'general':
            raise ValueError('场景偏好需要明确场景')
        if self.scope != 'context' and self.context != 'general':
            raise ValueError('只有场景偏好可指定场景')
        if self.dimension in {'energy', 'tempo'}:
            value = float(self.value)
            if not 0 <= value <= (1 if self.dimension == 'energy' else 400):
                raise ValueError('音频特征超出范围')
        return self
