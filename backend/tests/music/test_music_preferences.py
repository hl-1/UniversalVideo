"""Shared preference contracts and cross-entry feedback/ranking behavior."""
import time
import unittest
from unittest.mock import patch

from backend.modules.music import library
from backend.modules.music.agent import features, model, runtime, service
from backend.modules.music.agent.models import ParsedNeed, ResultMatch
from backend.modules.music.preferences import evidence, models, service as preferences, store
from backend.tests.music import test_music_agent as agent_tests


def candidate(artist='Artist', key='a'*64):
    return {'key':key,'title':'Song','artist':artist,'provider':'qq','identifier':key,
        'webpage_url':'https://y.qq.com/n/ryqq/songDetail/'+key,'duration':180,
        'source':{'kind':'online_search','label':'搜索'},
        'analysis':{'features':{'language':'日文','vocal_role':'lead','vocals':True,'scene_scores':{'放松':.8,'工作':.8}},
            'evidence':{'fields':{k:{'confidence':.9} for k in ('language','vocals','vocal_role','scene_scores')}}},
        'validation':{'identity':True,'playable':True,'full':True,'checked_at':time.time()}}


def profile():
    return {'revision':3,'agent_revision':2,'control_revision':1,'settings':models.Settings().model_dump(),
        'long_term':{'features':{},'evidence_refs':[]},'short_term':{'features':{}},'seeds':[],
        'agent_state':{},'controls':[],'contexts':{}}


class PreferenceRankingTests(unittest.TestCase):
    def test_no_implicit_scene_even_when_model_returns_relax(self):
        parsed=model.offline_parse('好听的日语歌曲，热门的，流行的',{})
        self.assertIsNone(parsed['scene'])
        self.assertEqual(parsed['query'],'日文 流行 热门')
        self.assertTrue(model.offline_parse('运动或睡眠',{})['clarification'])
        with patch.object(model.library,'database'), patch.object(model.store,'get',return_value={'context':{'limits':{'network_enabled':True}}}), patch.object(model,'structured',return_value=parsed|{'scene':'放松','genres':[]}):
            result=model.parse('test',{'need':'日语热门流行歌曲','preferences':{}},{'schema':{}})
            self.assertIsNone(result['scene'])
            self.assertEqual(result['genres'],['流行'])

    def test_affinity_reranks_without_changing_hard_requirements(self):
        p=profile();p['long_term']['features']={'artist':{'Artist':5}}
        parsed=ParsedNeed(scene='放松',languages=['日文']).model_dump()
        liked=features.match(candidate(),parsed,p)
        unfamiliar=features.match(candidate('Other','b'*64),parsed,p)
        self.assertGreater(liked['score'],unfamiliar['score'])
        self.assertLessEqual(liked['preference_weight'],.2)
        self.assertEqual(liked['profile_revision'],3)
        self.assertAlmostEqual(liked['score'],sum(liked['breakdown'].values()))
        ResultMatch.model_validate(liked)
        self.assertFalse(features.match(candidate(),parsed|{'languages':['英文']},p)['qualified'])
        blocked=candidate();blocked['preference_identity']={'recording_key':'recording','work_key':None}
        p['controls']=[{'scope':'recording','target_key':'recording','expires_at':None}]
        self.assertFalse(features.match(blocked,parsed,p)['qualified'])

    def test_cold_start_unknown_evidence_does_not_reduce_score(self):
        parsed=ParsedNeed(scene='放松').model_dump()
        result=features.match(candidate(),parsed,profile())
        self.assertEqual(result['preference_weight'],0)
        self.assertIsNone(result['preference_score'])
        self.assertEqual(result['base_score'],result['score'])
        personal=candidate();personal['source']['kind']='personal'
        self.assertEqual(features.match(personal,parsed,profile())['score'],result['score'])

    def test_context_preference_and_current_request_are_separate(self):
        p=profile();p['contexts']={'work':{'features':{'artist':{'Artist':5}}}}
        match=features.match(candidate(),ParsedNeed(scene='工作').model_dump(),p)
        unrelated=features.match(candidate(),ParsedNeed(scene='放松').model_dump(),p)
        self.assertGreater(match['preference_weight'],0)
        self.assertEqual(unrelated['preference_weight'],0)
        general=features.match(candidate(),ParsedNeed(languages=['日文']).model_dump(),p)
        self.assertTrue(general['qualified'])
        self.assertEqual(general['context'],'general')


class PreferenceIntegrationTests(unittest.TestCase):
    setUpClass=classmethod(agent_tests.AgentIntegrationTests.setUpClass.__func__)
    tearDownClass=classmethod(agent_tests.AgentIntegrationTests.tearDownClass.__func__)
    tearDown=agent_tests.AgentIntegrationTests.tearDown
    running=agent_tests.AgentIntegrationTests.running
    create=agent_tests.AgentIntegrationTests.create

    def setUp(self):
        agent_tests.AgentIntegrationTests.setUp(self)
        with library.database() as cursor:
            for table in ('music_discovery_feedback','music_discovery_events','music_discovery_identities','music_discovery_profiles'):
                cursor.execute('DELETE FROM '+table)

    def test_scene_favorite_reaches_shared_profile_and_can_be_removed(self):
        track=candidate();payload=library.TrackInput.model_validate(track).model_dump()
        for liked in (True,False):
            response=self.client.put('/api/library/favorites',json={'track':payload,'liked':liked,'context':'work'})
            self.assertEqual(response.status_code,200,response.text)
            with library.database() as cursor:
                p=evidence.build(cursor,self.user_id)
            self.assertEqual(bool(p['long_term']['features']),liked)
            if liked:
                self.assertEqual(p['contexts']['work']['features']['artist']['Artist'],p['long_term']['features']['artist']['Artist'])
            else:
                self.assertFalse(p['contexts'])

    def test_unplayed_track_feedback_is_reused_without_fabricated_playback(self):
        track=candidate();payload=library.TrackInput.model_validate(track)
        key=library.track_id(payload)
        body={'track_key':key,'track':payload.model_dump(),'reason':'dislike','scope':'recording','context':'work'}
        response=self.client.put('/api/music/discovery/feedback',json=body)
        self.assertEqual(response.status_code,200,response.text)
        state=self.client.get('/api/music/discovery/feedback',params={'track_keys':key}).json()
        self.assertTrue(state['track_states'][0]['disliked'])
        with library.database() as cursor:
            cursor.execute('SELECT COUNT(*) AS n FROM music_history WHERE user_id=%s',(self.user_id,))
            self.assertEqual(cursor.fetchone()['n'],0)
            p=preferences.snapshot(cursor,self.user_id)
            self.assertTrue(p['controls'])
        # A forged key and invalid context must not create usable feedback.
        self.assertEqual(self.client.put('/api/music/discovery/feedback',json=body|{'track_key':'f'*64}).status_code,422)
        self.assertEqual(self.client.put('/api/music/discovery/feedback',json=body|{'context':'invented'}).status_code,422)
        self.assertEqual(self.client.request('DELETE','/api/music/discovery/feedback',json=body).status_code,200)
        state=self.client.get('/api/music/discovery/feedback',params={'track_keys':key}).json()
        self.assertFalse(state['track_states'][0]['disliked'])

    def test_running_scene_uses_frozen_affinity_and_rechecks_new_dislike_before_publication(self):
        row=self.running({'target_count':1,'source_mode':'discover'})
        track=candidate();key=library.track_id(library.TrackInput.model_validate(track))
        service.add_candidates(row['run_id'],[track],track['source'])
        service.replace_candidate(row['run_id'],key,analysis=track['analysis'],validation=track['validation'])
        before=service.current_run(row['run_id'])
        self.assertEqual(len(service.qualified(before)),1)
        body={'track_key':key,'reason':'dislike','scope':'recording'}
        self.assertEqual(self.client.put('/api/music/discovery/feedback',json=body).status_code,200)
        runtime.finish(row['run_id'],None)
        finished=service.current_run(row['run_id'])
        self.assertFalse(finished['result']['tracks'])
        self.assertTrue(any('反馈' in reason for t in finished['result']['rejected'] for reason in t['reasons']))
        self.assertEqual(finished['context']['music_preferences']['revision'],before['context']['music_preferences']['revision'])
        self.assertGreater(finished['context']['music_preferences']['control_revision'],before['context']['music_preferences']['control_revision'])

    def test_feedback_revoke_covers_legacy_recording_alias_and_reports_work_scope(self):
        from backend.modules.music.preferences import identity
        first=candidate();second=candidate(key='b'*64)
        with library.database() as cursor:
            a=identity.ensure(cursor,self.user_id,first)
            b=identity.ensure(cursor,self.user_id,second)
            # Simulate historical separate recording keys before read-time alias grouping.
            cursor.execute('UPDATE music_discovery_identities SET recording_key=%s,work_key=%s WHERE user_id=%s AND track_key=%s',
                ('c'*64,'d'*64,self.user_id,b['track_key']))
        response=self.client.put('/api/music/discovery/feedback',json={'track_key':a['track_key'],'reason':'dislike'})
        self.assertEqual(response.status_code,200,response.text)
        state=self.client.get('/api/music/discovery/feedback',params={'track_keys':b['track_key']}).json()['track_states'][0]
        self.assertEqual(state['scopes'],['recording'])
        response=self.client.request('DELETE','/api/music/discovery/feedback',json={'track_key':b['track_key'],'reason':'dislike'})
        self.assertEqual(response.status_code,200,response.text)
        state=self.client.get('/api/music/discovery/feedback',params={'track_keys':a['track_key']}).json()['track_states'][0]
        self.assertFalse(state['disliked'])
        self.client.put('/api/music/discovery/feedback',json={'track_key':b['track_key'],'reason':'dislike','scope':'work'}).raise_for_status()
        state=self.client.get('/api/music/discovery/feedback',params={'track_keys':b['track_key']}).json()['track_states'][0]
        self.assertEqual(state['scopes'],['work'])
