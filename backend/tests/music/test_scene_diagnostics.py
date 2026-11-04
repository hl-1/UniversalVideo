from __future__ import annotations

import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from fastapi import HTTPException

from backend.modules.music.agent import budget, capabilities, diagnostics, features, mcp, model, platforms, runtime, store, validation, work
from backend.modules.music.agent.faults import ModelFault, SourceFault, ToolInputError


class PlaylistRecallTests(unittest.TestCase):
    def test_netease_rejection_and_qq_filter_reuse_normal_song_search(self):
        music = platforms.music
        for provider in ('netease', 'qq'):
            with self.subTest(provider=provider):
                if provider == 'netease':
                    payloads = [{'code':405}, {'code':200, 'result':{'songs':[
                        {'id':901, 'name':'真实候选格式', 'artists':[{'name':'歌手'}], 'duration':180000}]}}]
                else:
                    payloads = [{'code':0, 'search':{'code':0, 'data':{'code':0,
                        'body':{'songlist':{'list':[]}}, 'meta':{'is_filter':-2, 'estimate_sum':93}}}},
                        {'code':0, 'data':{'song':{'list':[
                            {'mid':'qq901', 'title':'真实候选格式', 'singer':[{'name':'歌手'}], 'interval':180}]}}}]
                charge = Mock()
                with patch.dict(music.search_cache, {}, clear=True), \
                     patch.object(music, '_json', side_effect=payloads) as request, \
                     patch.object(music, '_search', wraps=music._search) as shared:
                    result = platforms.playlist_candidates(provider, '放松 日文歌', 1, charge)
                shared.assert_called_once_with(provider, '放松 日文歌', 1)
                self.assertEqual(result['tracks'][0]['provider'], provider)
                self.assertTrue(result['tracks'][0]['identifier'])
                self.assertNotIn('token', result['tracks'][0])
                self.assertEqual(result['fallback']['cause']['code'],
                    'SOURCE_BUSINESS_ERROR' if provider == 'netease' else 'SOURCE_RESULTS_FILTERED')
                self.assertEqual(charge.call_count, 2)
                if provider == 'qq':
                    self.assertIn('client_search_cp', request.call_args.args[0])
                else:
                    self.assertEqual(request.call_args.kwargs['data']['type'], 1)

    def test_valid_playlists_do_not_add_song_search_or_search_cost(self):
        payload = {'code':200, 'result':{'playlists':[{'id':90,'name':'日文歌'}], 'playlistCount':1}}
        with patch.object(platforms.music, '_json', return_value=payload), \
             patch.object(platforms.music, '_search') as shared:
            charge = Mock()
            result = platforms.playlist_candidates('netease', '日语', 1, charge)
        self.assertEqual(result['playlists'][0]['playlist_id'], '90')
        charge.assert_called_once_with(search_rounds=1)
        shared.assert_not_called()

    def test_policy_stops_and_exhausted_search_budget_never_dispatch_fallback(self):
        for error in (budget.BudgetExceeded('额度用完','network_requests'), HTTPException(403,'禁止联网'),
                      ModelFault('模型已停止')):
            with self.subTest(error=type(error).__name__), \
                 patch.object(platforms, 'search_playlists', side_effect=error), \
                 patch.object(platforms.music, '_search') as shared:
                with self.assertRaises(type(error)):
                    platforms.playlist_candidates('qq', '日语', 1, Mock())
                shared.assert_not_called()
        with patch.object(platforms, 'search_playlists', return_value={'playlists':[]}), \
             patch.object(platforms.music, '_search') as shared:
            with self.assertRaises(budget.BudgetExceeded):
                platforms.playlist_candidates('qq', '日语', 1,
                    Mock(side_effect=budget.BudgetExceeded('搜索额度用完', 'search_rounds')))
            shared.assert_not_called()

    def test_missing_qq_list_is_a_protocol_error_and_real_empty_stays_distinct(self):
        for payload, code in (({'body':{}}, 'SOURCE_INVALID_RESPONSE'),
                              ({'body':{'songlist':{'list':[]}}, 'meta':{'sum':0}}, None)):
            with self.subTest(code=code), patch.object(platforms.music, '_qq_call', return_value=payload):
                if code:
                    with self.assertRaises(SourceFault) as error:
                        platforms.search_playlists('qq', '日语', 1, Mock())
                    self.assertEqual(error.exception.code, code)
                else:
                    self.assertEqual(platforms.search_playlists('qq', '日语', 1, Mock())['playlists'], [])


class KugouAndDiagnosticsTests(unittest.TestCase):
    def test_planner_only_exposes_search_for_authorized_sources(self):
        tools = [{'type':'function','function':{'name':t.name,'parameters':t.parameters}}
                 for t in mcp.server._tool_manager.list_tools()]
        selected = capabilities.planning_tools({'context':{'limits':{'sources':['qq']}}}, tools)
        self.assertEqual({t['function']['name'] for t in selected}, {'search_online_tracks','search_online_playlists'})
        self.assertTrue(all(t['function']['parameters']['properties']['provider']['enum'] == ['qq'] for t in selected))
        with self.assertRaises(ToolInputError):
            capabilities.validate('get_track_features', {'keys':['x']}, ['qq'], allowed=['search_online_tracks'])

    def test_tool_modes_preserve_open_maps_and_validate_strict_closed_objects(self):
        from backend.agents import tool_contracts
        tool = {'type':'function','function':{'name':'search','parameters':{'type':'object',
            'properties':{'page':{'type':'integer','default':1},'filter':{'anyOf':[{'type':'string'},{'type':'null'}]}},
            'required':['filter']}}}
        with patch.object(tool_contracts, 'mode', return_value='strict'):
            result = tool_contracts.prepare([tool], {})
            self.assertEqual(result[0]['function']['parameters']['required'], ['page','filter'])
            self.assertFalse(result[0]['function']['parameters']['additionalProperties'])
            self.assertNotIn('default', result[0]['function']['parameters']['properties']['page'])
            self.assertEqual(tool_contracts.prepare(result, {}), result)
            opened = {'type':'function','function':{'name':'map','parameters':{'type':'object','additionalProperties':{'type':'string'}}}}
            with self.assertRaises(HTTPException):
                tool_contracts.prepare([opened], {})
        with patch.object(tool_contracts, 'mode', return_value='validated'):
            self.assertEqual(tool_contracts.prepare([opened], {})[0]['function']['parameters'], opened['function']['parameters'])
        self.assertEqual(tool['function']['parameters']['properties']['page']['default'], 1)

    def test_language_aliases_match_in_both_directions_without_relaxing_constraints(self):
        from backend.modules.music.agent.models import Preferences
        self.assertEqual(Preferences(languages=['日语','Japanese','日文']).languages, ['日文'])
        parsed = model.offline_parse('日文放松', {'languages':['日文']})
        track = {'title':'歌曲','artist':'歌手','analysis':{'features':{'vocals':True,'language':'日语'},
            'evidence':{'fields':{key:{'confidence':.9} for key in ('vocals','language')}}}}
        for wanted, actual in [('日语','日文'),('日文','Japanese'),('Japanese','日语')]:
            track['analysis']['features']['language'] = actual
            self.assertNotIn('未满足人声歌曲的语言条件', features.match(track, parsed | {'languages':[wanted]})['reasons'])
        track['analysis']['features']['language'] = '英文'
        self.assertIn('未满足人声歌曲的语言条件', features.match(track, parsed)['reasons'])

    def test_full_song_requirement_rejects_explicit_preview_versions_without_duration_guessing(self):
        parsed = model.offline_parse('完整日文歌', {'full_playback_required':True})
        for title in ('SLOW DOWN (试听版)','歌曲（片段版）','Song [Preview]','Song snippet'):
            with self.subTest(title=title):
                track = {'title':title,'artist':'歌手'}
                self.assertTrue(features.metadata_excluded(track, parsed))
                self.assertIn('试听或片段', features.metadata_rejection(track, parsed))
                self.assertFalse(features.metadata_excluded(track, parsed | {'full_playback_required':False}))
        for title in ('片段回忆','Song (Live)','Song (Demo)'):
            self.assertFalse(features.metadata_excluded({'title':title,'artist':'歌手','duration':48}, parsed))

    def test_limit_events_are_informational_and_still_stop_new_work(self):
        for timed in (diagnostics.span, work.timing):
            with self.subTest(timed=timed), patch.object(diagnostics, 'emit') as emit:
                with self.assertRaises(budget.BudgetExceeded):
                    with timed('semantic'):
                        raise budget.BudgetExceeded('达到单次上限', 'model_input')
                self.assertEqual(emit.call_args.args[1], 'limited')

    def test_large_planner_history_fits_input_limit_and_retains_constraints(self):
        parsed = model.offline_parse('放松，日文歌', {'languages':['日文'], 'source_mode':'discover'})
        row = {'request':{'need':'放松，日文歌', 'parsed':parsed}, 'context':{'limits':{'sources':['netease','qq','kugou']},
            'candidates':[], 'online_playlists':[{'provider':'kugou','playlist_id':str(i),'name':'日文歌单'*100,
                'description':'介绍'*5000,'thumbnail':'https://image.test/'+'x'*1000} for i in range(30)],
            'tool_results':[{'tool':'get_track_features','arguments':{'keys':['a'*64]*20},'count':20} for _ in range(12)],
            'attempted_tools':[store.tool_signature('get_track_features', {'keys':['x'*64]*20})]*30}}
        row['context']['tool_results'][0] = {'tool':'search_online_playlists','arguments':{'provider':'netease','query':'日文'},
            'count':0,'error':{'code':'SOURCE_BUSINESS_ERROR','message':'来源拒绝搜索','business_code':'405'}}
        tools = [{'type':'function','function':{'name':t.name,'parameters':t.parameters,'description':t.description}}
                 for t in mcp.server._tool_manager.list_tools() if t.name != 'save_playlist']
        messages = runtime.planning_messages(row, tools, True)
        self.assertLessEqual(model.input_tokens(messages, tools), model.INPUT_LIMITS['planning'])
        payload = json.loads(messages[-1]['content'])
        self.assertEqual(payload['request'], parsed)
        self.assertEqual(len(payload['provider_capabilities']), 3)
        self.assertEqual(payload['source_errors'][0]['error']['business_code'], '405')
        self.assertNotIn('thumbnail', messages[-1]['content'])
        self.assertNotIn('description', messages[-1]['content'])

    def test_kugou_keyword_search_pagination_and_normalization(self):
        payload = {'status': 1, 'error_code': 0, 'data': {'total': 21, 'lists': [
            {'specialid': 4043783, 'specialname': '<b>日语</b> 放松', 'song_count': 15,
             'img': 'https://example.com/{size}.jpg', 'intro': '介绍'}, {'specialid': 'invalid'}]}}
        charge = Mock()
        with patch.object(platforms.music, '_json', return_value=payload) as request:
            result = platforms.search_playlists('kugou', '日语 放松', 2, charge)
        charge.assert_called_once_with(search_rounds=1)
        self.assertEqual(result['playlists'][0]['playlist_id'], '4043783')
        self.assertEqual(result['playlists'][0]['name'], '日语 放松')
        self.assertEqual(result['playlists'][0]['thumbnail'], 'https://example.com/240.jpg')
        self.assertTrue(result['has_more'])
        self.assertEqual(request.call_args.kwargs['params']['page'], 2)
        self.assertTrue(request.call_args.args[0].startswith('https://'))

    def test_empty_business_failure_and_bad_format_are_distinct(self):
        for data, expected in (({'status': 1, 'data': {'lists': [], 'total': 0}}, None),
                               ({'status': 0, 'error_code': 300}, 'SOURCE_BUSINESS_ERROR'),
                               ({'status': 1, 'data': {}}, 'SOURCE_INVALID_RESPONSE')):
            with self.subTest(data=data), patch.object(platforms.music, '_json', return_value=data):
                if expected:
                    with self.assertRaises(SourceFault) as caught:
                        platforms.search_playlists('kugou', '日语', 1, Mock())
                    self.assertEqual(caught.exception.code, expected)
                else:
                    self.assertEqual(platforms.search_playlists('kugou', '日语', 1, Mock())['playlists'], [])

    def test_kugou_reuses_reader_with_correct_offsets_and_policy_propagation(self):
        from backend.modules.music import playlists
        payload = {'playlist': {'total': 25, 'name': '歌单', 'range_complete': True},
                   'tracks': [{'title': '歌'}] * 5, 'warnings': []}
        with patch.object(playlists, 'read', return_value=payload) as reader:
            result = platforms.playlist_tracks('kugou', '125032', 20, 5, Mock())
        self.assertEqual(result['next_offset'], 25)
        self.assertFalse(result['has_more'])
        self.assertEqual(reader.call_args.kwargs, {'start': 21, 'limit': 5, 'explicit_range': True})
        with patch.object(playlists, 'read', side_effect=budget.BudgetExceeded('网络额度', 'network_requests')):
            with self.assertRaises(budget.BudgetExceeded):
                platforms.playlist_tracks('kugou', '125032', 0, 20, Mock())

    def test_schema_and_execution_gate_share_kugou_capability(self):
        tool = mcp.server._tool_manager.get_tool('search_online_playlists')
        self.assertIn('kugou', tool.parameters['properties']['provider']['enum'])
        capabilities.validate('search_online_playlists', {'provider': 'kugou', 'query': '日语'}, ['kugou'])
        for name, args, sources in (
            ('search_online_playlists', {'provider': 'kugou', 'query': '日语'}, ['qq']),
            ('search_online_playlists', {'provider': 'kugou', 'query': '日语', 'unsupported': 1}, ['kugou']),
            ('search_online_tracks', {'provider': 'qq', 'query': ''}, ['qq']),
            ('save_playlist', {}, []), ('invented', {}, [])):
            with self.subTest(name=name, args=args), self.assertRaises(ToolInputError):
                capabilities.validate(name, args, sources)

    def test_mcp_unwraps_nested_protocol_error(self):
        async def fail(*args):
            raise ExceptionGroup('transport', [ExceptionGroup('session', [ModelFault('模型协议错误')])])
        with patch.object(mcp.LocalClient, 'request', fail):
            with self.assertRaisesRegex(ModelFault, '模型协议错误'):
                mcp.LocalClient('test').call('list_music_categories', {})

    def test_policy_error_wins_over_transport_cleanup_error(self):
        for policy in (budget.BudgetExceeded('额度已用完'), HTTPException(403, '禁止联网'), work.Stopped('已取消')):
            wrapped = ExceptionGroup('transport', [RuntimeError('closing'), ExceptionGroup('nested', [policy])])
            self.assertIs(diagnostics.unwrap(wrapped), policy)
        self.assertEqual(diagnostics.classify(requests.Timeout(), 'qq')['code'], 'SOURCE_TIMEOUT')
        self.assertEqual(diagnostics.classify(ToolInputError('参数错误'))['code'], 'INVALID_TOOL_ARGUMENTS')

    def test_public_diagnostics_redact_sensitive_text_and_remain_bounded(self):
        value = diagnostics.safe('token=secret https://cdn.test/song?sign=private Authorization: Bearer abc')
        for secret in ('=secret', 'cdn.test', 'private', 'abc'):
            self.assertNotIn(secret, value)
        context = {}
        for i in range(150):
            context = diagnostics.append(context, {'id': i})
        self.assertEqual(len(context['diagnostics']), 120)
        self.assertEqual(context['diagnostics'][0]['id'], 30)

    @patch.object(runtime.service, 'network_allowed', return_value=True)
    def test_source_rotation_covers_authorized_providers_then_stops_at_budget(self, _):
        row = {'run_id': 'test', 'request': {'need': '日语 放松', 'parsed': {'source_mode': 'discover'}},
               'context': {'tool_results': [{'error': 'empty'}], 'budget': {'search_rounds': 1},
                           'limits': {'sources': ['kugou', 'qq', 'netease'], 'search_rounds': 5, 'network_requests': 300}}}
        attempted = {store.tool_signature('search_online_playlists', {'provider': 'kugou', 'query': '日语 放松', 'page': 1})}
        first = runtime.fallback_tool(row, attempted)
        self.assertEqual(first[1]['provider'], 'qq')
        attempted.add(store.tool_signature(*first))
        self.assertEqual(runtime.fallback_tool(row, attempted)[1]['provider'], 'netease')
        row['context']['budget']['search_rounds'] = 5
        self.assertIsNone(runtime.fallback_tool(row, attempted))
        row['context']['budget']['search_rounds'] = 1
        row['request']['parsed']['source_mode'] = 'personal_only'
        self.assertIsNone(runtime.fallback_tool(row, attempted))

    def test_incomplete_audio_tries_at38_and_decodes_full_backup(self):
        music = validation.music
        track = music.Track(provider='qq', identifier='abc', title='歌曲', artist='歌手', duration=180,
                            webpage_url='https://y.qq.com/n/ryqq/songDetail/abc').model_dump()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.headers = {'Content-Length': '5'}
        response.iter_content.return_value = [b'audio']
        with patch.object(validation, 'local_path', return_value=None), \
             patch.object(music, 'parse_url', return_value=SimpleNamespace(model_dump=lambda: track)), \
             patch.object(music, '_json', return_value={'data': {'url': 'https://audio.test/preview'}}), \
             patch.object(music, '_at38_url', return_value='https://audio.test/full') as backup, \
             patch.object(validation.network, 'public_get', return_value=response) as download, \
             patch.object(validation, 'probe_audio', side_effect=[{'duration': 30}, {'duration': 180}]), \
             patch.object(work, 'run_process', return_value=SimpleNamespace(returncode=0)) as decode:
            result = validation.validate(track, Mock(), True)
        self.assertTrue(result['full'], result)
        self.assertEqual(download.call_count, 2)
        backup.assert_called_once()
        decode.assert_called_once()


class SceneContractTests(unittest.TestCase):
    def setUp(self):
        self.events = patch.object(diagnostics, 'emit').start()
        self.addCleanup(patch.stopall)
    @staticmethod
    def semantic(scores=None):
        return {'vocal_role':'lead', 'language':'日文', 'themes':['失恋','思念'], 'moods':['伤感'],
                'scene_scores':scores or {'情歌':.8,'放松':.5}, 'confidence':.9}

    @staticmethod
    def jobs():
        return [{'key':key, 'song':key, 'messages':[{'role':'system','content':'Analyze JSON'},
            {'role':'user','content':json.dumps({'title':key,'artist':'Artist','lyrics':'evidence-'+key})}]}
            for key in ('good','lemon','next')]

    def test_same_need_normalizes_aliases_genre_and_popularity(self):
        from backend.modules.music.agent.models import ParsedNeed
        for text in ('好听的日语歌曲，热门的，流行的','推荐热门日文流行歌','Japanese流行歌曲，热门'):
            parsed = model.offline_parse(text, {})
            self.assertEqual((parsed['languages'], parsed['genres'], parsed['popularity']), (['日文'],['流行'],'popular'))
            self.assertEqual(parsed['themes'], [])
            self.assertIsNone(parsed['scene'])
            self.assertEqual(parsed['query'], '日文 流行 热门')
        parsed = ParsedNeed(themes=['热门','流行','失恋','思念']).model_dump()
        self.assertEqual((parsed['genres'], parsed['popularity'], parsed['themes']), (['流行'],'popular',['失恋','思念']))
        parsed = model.offline_parse('日语流行热门歌曲', {'languages':['英文'], 'genres':['爵士'], 'popularity':'niche'})
        self.assertEqual((parsed['languages'], parsed['genres'], parsed['popularity']), (['英文'],['爵士'],'niche'))
        parsed = model.offline_parse('放松', {'languages':['Japanese'], 'genres':['pop'], 'popularity':'popular'})
        self.assertEqual(parsed['query'], '日文 流行 热门 放松')
        parsed = model.offline_parse('英文歌，不要流行，不要热门', {})
        self.assertEqual((parsed['genres'], parsed['popularity']), ([], 'any'))
        self.assertNotIn('need', json.loads(runtime.planning_messages({'request':{'need':'原始措辞', 'parsed':parsed},
            'context':{'limits':{'sources':[]}}}, [])[-1]['content']))

    def test_schema_rejects_theme_keys_out_of_range_and_nonfinite_scores(self):
        from pydantic import ValidationError
        schema = features.SemanticFeatures.model_json_schema()['properties']['scene_scores']
        self.assertEqual(set(schema['propertyNames']['enum']), set(features.SCENES))
        self.assertEqual((schema['additionalProperties']['minimum'],schema['additionalProperties']['maximum']), (0,1))
        features.SemanticFeatures.model_validate(self.semantic())
        for scores in ({'失恋':.9}, {'思念':.75}, {'放松':1.1}, {'放松':-.1}, {'放松':float('nan')}):
            with self.assertRaises(ValidationError) as raised:
                features.SemanticFeatures.model_validate(self.semantic(scores))
            issues = model.validation_issues(raised.exception)
            self.assertIn('scene_scores', issues[0]['field'])
            self.assertNotIn('input', json.dumps(issues))
            self.assertEqual(issues[0]['range'], [0,1])

    def test_batch_keeps_success_before_repair_and_only_retries_bad_song(self):
        jobs = self.jobs()[:2]
        replies = [{'good':self.semantic(), 'lemon':self.semantic({'失恋':.9,'放松':.5})},
                   self.semantic({'失恋':.75,'思念':.75})]
        with patch.object(model, 'complete', side_effect=[{'content':json.dumps(v), 'finish_reason':'stop'} for v in replies]) as call:
            results = features._semantic('run', jobs)
            good, errors = next(results)
            self.assertEqual(list(good), ['good'])
            self.assertFalse(errors)
            self.assertEqual(call.call_count, 1)
            good, errors = next(results)
            self.assertFalse(good)
            self.assertEqual(list(errors), ['lemon'])
            with self.assertRaises(StopIteration): next(results)
            self.assertEqual(call.call_count, 2)
            correction = call.call_args
            text = json.dumps(correction.args[1], ensure_ascii=False)
            self.assertNotIn('evidence-good', text)
            for term in ('scene_scores', '失恋', '工作', 'themes'): self.assertIn(term, text)
            self.assertTrue(correction.kwargs['correction'])
            self.assertEqual(correction.kwargs['signature'], call.call_args_list[0].kwargs['signature'])
            self.assertEqual(errors['lemon']['details']['issues'][0]['value'], '失恋')

    def test_completed_song_survives_later_policy_failure(self):
        from backend.agents.gateway import UsagePending
        jobs = self.jobs()[:2]
        def analyzer(run_id, track, *args, **kwargs):
            value = yield next(j for j in jobs if j['key'] == track['key'])
            return {'features':value, 'evidence':{}}
        tracks = [{'key':j['key'],'title':j['key'],'artist':'Artist'} for j in jobs]
        for failure in (budget.BudgetExceeded('额度用完','tokens'), HTTPException(409,'任务已停止'),
                        ModelFault('供应商失败'), UsagePending('用量待核对', reserved_tokens=100)):
            saved = []
            with patch.object(features, '_analyze', side_effect=analyzer), patch.object(model, 'complete', side_effect=[
                    {'content':json.dumps({'good':self.semantic(),'lemon':self.semantic({'失恋':.9})}), 'finish_reason':'stop'}, failure]):
                with self.assertRaises(type(failure)):
                    features.analyze_many('run', tracks, Mock(), True, on_result=lambda t,v:saved.append(t['key']))
            self.assertEqual(saved, ['good'])

    def test_all_invalid_and_correction_exhaustion_are_bounded(self):
        from backend.modules.music.agent.faults import ModelOutputError
        reply = {'content':json.dumps({j['key']:self.semantic({'失恋':.9}) for j in self.jobs()[:2]}),'finish_reason':'stop'}
        for second in (reply, ModelOutputError('模型格式纠错次数已用完，已停止调用')):
            with patch.object(model, 'complete', side_effect=[reply, second]) as call:
                results = list(features._semantic('run', self.jobs()[:2]))
                self.assertEqual(call.call_count, 2)
                self.assertEqual(sum(len(e) for g,e in results), 2)
                self.assertFalse(any(g for g,e in results))
                if isinstance(second, ModelOutputError):
                    for _, errors in results:
                        for error in errors.values():
                            self.assertTrue(error['details']['correction_skipped'])
                            self.assertIn('scene_scores.失恋', error['message'])
                            self.assertIn('纠错额度已用完', error['message'])


    def test_batch_unknown_candidate_still_stops_the_task(self):
        with patch.object(model, 'complete', return_value={'content':json.dumps({'invented':self.semantic()}),'finish_reason':'stop'}):
            with self.assertRaisesRegex(ModelFault,'编造'):
                list(features._semantic('run', self.jobs()[:2]))

    def test_format_failure_is_not_cached_or_qualified_and_next_song_continues(self):
        jobs = self.jobs()
        def analyzer(run_id, track, *args, **kwargs):
            value = yield next(j for j in jobs if j['key'] == track['key'])
            return {'features':value, 'evidence':{}}
        tracks = [{'key':j['key'],'title':j['key'],'artist':'Artist'} for j in jobs]
        # Force two batches: valid next song must still be analyzed after a failed correction.
        replies = [{'good':self.semantic(),'lemon':self.semantic({'失恋':.9})}, self.semantic({'思念':.8}), self.semantic()]
        saved = []
        with patch.object(features, '_analyze', side_effect=analyzer), patch.object(model, 'input_tokens', return_value=7000), \
             patch.object(model, 'complete', side_effect=[{'content':json.dumps(v),'finish_reason':'stop'} for v in replies]) as call:
            values = features.analyze_many('run', tracks, Mock(), True, on_result=lambda t,v:saved.append((t,v)))
        self.assertEqual([t['key'] for t,v in values], ['good','lemon','next'])
        self.assertEqual(len(saved), 3)
        bad = saved[1][0] | {'analysis':saved[1][1]}
        self.assertFalse(features.semantic_eligible(bad, model.offline_parse('放松',{})))
        self.assertIn('scene_scores', features.match(bad, model.offline_parse('放松',{}))['reasons'][0])
        self.assertEqual(call.call_count, 3)


class SceneGraphIntegrationTests(unittest.TestCase):
    # Reuse the existing isolated MySQL schema, temporary media and Redis namespace.
    from backend.tests.music.test_music_agent import AgentIntegrationTests as _base
    setUpClass = classmethod(_base.setUpClass.__func__)
    tearDownClass = classmethod(_base.tearDownClass.__func__)
    setUp = _base.setUp
    tearDown = _base.tearDown
    create = _base.create
    running = _base.running
    real_mcp_transport = _base.real_mcp_transport

    def test_partial_semantic_batch_persists_valid_songs_and_continues_to_target(self):
        from backend.modules.music.agent import service, auth
        from backend.modules.music import library
        row = self.running({'scene':'情歌','languages':['日文'],'target_count':2,'source_mode':'discover'})
        tracks = self._base.performance_candidates(self, row, 3)
        good, bad, next_track = tracks
        replies = [
            {'content':json.dumps({good['key']:SceneContractTests.semantic(), bad['key']:SceneContractTests.semantic({'失恋':.9})}), 'finish_reason':'stop'},
            {'content':json.dumps(SceneContractTests.semantic({'思念':.75})), 'finish_reason':'stop'},
            {'content':json.dumps(SceneContractTests.semantic()), 'finish_reason':'stop'}]
        calls = []
        def complete(*args, **kwargs):
            if len(calls) == 1:
                current = service.current_run(row['run_id'])
                self.assertTrue(current['context']['candidates'][0].get('analysis'))
                self.assertFalse(current['context']['candidates'][1].get('analysis'))
            calls.append(kwargs)
            return replies.pop(0)
        lyrics = {'text':'[00:01]あなたの声を聞いている', 'source':'test', 'document_complete':True, 'instrumental':None}
        with patch.object(features.platforms, 'track_lyrics', return_value=lyrics), patch.object(model, 'complete', side_effect=complete):
            result = service.execute(auth.issue(row), 'get_track_features', {'keys':[t['key'] for t in tracks[:2]]})
            self.assertIsNone(result['error'])
            current = service.current_run(row['run_id'])
            self.assertIn('analysis_error',current['context']['candidates'][1]['analysis']['evidence'])
            self.assertFalse(current['context'].get('model_stop'))
            result = service.execute(auth.issue(current), 'get_track_features', {'keys':[next_track['key']]})
            self.assertIsNone(result['error'])
        self.assertEqual(len(calls), 3)
        self.assertTrue(calls[1]['correction'])
        with library.database() as cursor:
            cursor.execute('SELECT track_key FROM music_track_features WHERE user_id=%s', (self.user_id,))
            cached = {t['track_key'] for t in cursor.fetchall()}
        self.assertEqual(cached, {good['key'],next_track['key']})
        valid = {'checked_at':time.time(),'identity':True,'playable':True,'full':True,'duration':180,'reason':'test'}
        with patch.object(validation,'validate',return_value=valid), patch.object(features,'prefetch_lyrics'):
            for group in (tracks[:2],tracks[2:]):
                current = service.current_run(row['run_id'])
                result = service.execute(auth.issue(current),'validate_tracks',{'keys':[t['key'] for t in group]})
                self.assertIsNone(result['error'])
        runtime.finish(row['run_id'],None,row['worker_id'])
        current = service.current_run(row['run_id'])
        self.assertEqual(current['status'],'finished')
        self.assertEqual(len(current['result']['tracks']),2)
        public = store.public(current)
        self.assertEqual(public['progress']['analysis_failures'],1)
        self.assertIn('scene_scores',current['result']['rejected'][0]['reasons'][0])

    def pending_call(self, *, duplicate=False):
        from backend.agents import config, gateway, music, store as public_store
        with patch.object(config, 'engine', return_value='langgraph'):
            row = self.running({'source_mode':'discover'})
        cfg = {'model':'test','base_url':'https://example.invalid/v1','api_key':'test'}
        def timeout(task_id, messages, tools=None, **kwargs):
            request = {'messages':messages,'tools':tools,'max_output':kwargs['max_output'],'json':kwargs['json_output']}
            call, _ = gateway.reserve(task_id, kwargs['phase'], cfg, request, 100)
            gateway.dispatch(call)
            failure = diagnostics.classify(TimeoutError(), stage='semantic')
            gateway.settle(call, None, {'failure':failure}, dispatched=True, error=failure['code'])
        def analyze(*args, **kwargs):
            return music.complete(row['run_id'], [{'role':'user','content':'test'}], max_output=100)
        track = validation.library.TrackInput(title='待分析歌曲',artist='歌手',provider='netease',identifier='901',
            webpage_url='https://music.163.com/song?id=901',duration=180).model_dump() | {'key':'candidate','source':{'kind':'online_search'}}
        with validation.library.database() as cursor:
            row = store.update(cursor,row,context=row['context'] | {'candidates':[track]})
        with self.real_mcp_transport(), patch.object(model.ai, 'load_config', return_value=cfg), \
             patch.object(gateway, 'chat', side_effect=timeout), patch.object(features, 'analyze_many', side_effect=analyze):
            with self.assertRaises(gateway.UsagePending) as caught:
                runtime.execute_run(row, None)
        runtime.handle_failure(row['run_id'], row['worker_id'], caught.exception)
        saved = runtime.service.current_run(row['run_id'])
        self.assertEqual(saved['status'], 'usage_pending')
        self.assertIsNone(saved['context'].get('error'))
        self.assertEqual(saved['context']['usage_pending']['call_id'], caught.exception.details['call_id'])
        self.assertEqual(saved['context']['usage_pending']['cause']['code'], 'MODEL_TIMEOUT')
        self.assertIn('超时', saved['context']['usage_pending']['message'])
        self.assertEqual(saved['context']['budget']['model_calls'], 1)
        self.assertEqual(budget.usage(saved['context'])['actual'], 0)
        if duplicate:
            with validation.library.database() as cursor:
                context = dict(saved['context'])
                request = dict(context['model_requests'][0]) | {'id':'another'}
                context['model_requests'].append(request)
                store.update(cursor,saved,context=context)
                cursor.execute('UPDATE agent_model_calls SET `usage`=%s WHERE id=%s', ('{}', caught.exception.details['call_id']))
        with validation.library.database() as cursor:
            public = public_store.get(cursor,row['run_id'])
        return saved, public, caught.exception.details['call_id']

    def test_real_mcp_pending_usage_survives_actions_and_reconciles_both_ledgers(self):
        from backend.agents import gateway, store as public_store
        saved, public, call_id = self.pending_call()
        gateway.reconcile(call_id, public['revision'], 30, 'verified-test-record', self.user_id)
        saved = runtime.service.current_run(saved['run_id'])
        self.assertEqual(saved['status'], 'interrupted')
        self.assertNotIn('model_stop', saved['context'])
        self.assertNotIn('usage_pending', saved['context'])
        self.assertEqual(budget.usage(saved['context']), {'actual':30,'reserved':0,'unconfirmed':0})
        self.assertEqual(saved['result']['budget']['tokens'],30)
        with validation.library.database() as cursor:
            public = public_store.get(cursor, saved['run_id'])
        with self.assertRaises(HTTPException):
            gateway.reconcile(call_id, public['revision'], 30, 'duplicate', self.user_id)

    def test_ambiguous_legacy_association_rolls_back_both_ledgers(self):
        from backend.agents import gateway
        saved, public, call_id = self.pending_call(duplicate=True)
        with self.assertRaises(HTTPException):
            gateway.reconcile(call_id, public['revision'], 30, 'verified-test-record', self.user_id)
        with validation.library.database() as cursor:
            cursor.execute('SELECT state,actual_tokens FROM agent_model_calls WHERE id=%s', (call_id,))
            self.assertEqual(cursor.fetchone(), {'state':'unknown','actual_tokens':None})
        self.assertEqual(budget.usage(runtime.service.current_run(saved['run_id'])['context'])['actual'],0)

    def test_reconciliation_after_cancellation_settles_without_reviving_task(self):
        from backend.agents import gateway, store as public_store
        saved, public, call_id = self.pending_call()
        with validation.library.database() as cursor:
            saved = store.get(cursor,saved['run_id'],lock=True)
            store.update(cursor,saved,status='cancelled')
            public = public_store.get(cursor,saved['run_id'])
        gateway.reconcile(call_id,public['revision'],17,'verified-test-record',self.user_id)
        saved = runtime.service.current_run(saved['run_id'])
        self.assertEqual(saved['status'],'cancelled')
        self.assertEqual(budget.usage(saved['context']), {'actual':17,'reserved':0,'unconfirmed':0})

    def test_gateway_admission_rejection_refunds_local_request_count(self):
        from backend.agents import config, gateway, music
        with patch.object(config, 'engine', return_value='langgraph'):
            row = self.running()
        cfg = {'model':'test','base_url':'https://example.invalid/v1','api_key':'test'}
        with patch.object(model.ai, 'load_config', return_value=cfg), \
             patch.object(gateway, 'chat', side_effect=HTTPException(409,'预算不足')):
            with self.assertRaises(HTTPException):
                music.complete(row['run_id'], [{'role':'user','content':'test'}], max_output=100, phase='planning')
        context = runtime.service.current_run(row['run_id'])['context']
        self.assertEqual(context['budget']['model_calls'],0)
        self.assertEqual(context['budget']['decisions'],0)
        self.assertEqual(budget.usage(context), {'actual':0,'reserved':0,'unconfirmed':0})

    def test_real_mcp_song_fallback_stores_candidates_coverage_and_original_cause(self):
        from backend.agents import config
        from backend.infrastructure import network
        from backend.modules.music.agent import auth, service
        music = platforms.music
        for provider in ('netease', 'qq'):
            with self.subTest(provider=provider):
                with patch.object(config, 'engine', return_value='langgraph'):
                    row = self.running({'source_mode':'discover'})
                payloads = ([{'code':405}, {'code':200, 'result':{'songs':[
                    {'id':902,'name':'候选歌曲','artists':[{'name':'歌手'}],'duration':180000}]}}]
                    if provider == 'netease' else [{'code':0,'search':{'code':0,'data':{
                        'body':{'songlist':{'list':[]}},'meta':{'estimate_sum':93}}}},
                        {'code':0,'data':{'song':{'list':[
                            {'mid':'qq902','title':'候选歌曲','singer':[{'name':'歌手'}],'interval':180}]}}}])
                def request(*args, **kwargs):
                    network.charge_request()
                    return payloads.pop(0)
                with self.real_mcp_transport(), patch.dict(music.search_cache, {}, clear=True), \
                     patch.object(music, '_json', side_effect=request), patch.object(model, 'complete') as llm:
                    response = mcp.LocalClient(auth.issue(row)).call('search_online_playlists',
                        {'provider':provider,'query':'放松 日文歌'})
                self.assertIsNone(response['error'], response)
                self.assertEqual(response['data']['tracks'][0]['source']['kind'], 'online_search')
                self.assertEqual(response['cost']['search_rounds'], 2)
                self.assertEqual(response['cost']['network_requests'], 2)
                llm.assert_not_called()
                runtime.queue_adjustment(row, 'search_online_playlists', response)
                saved = service.current_run(row['run_id'])
                public = store.public(saved)
                self.assertEqual(public['progress']['counts']['candidates'], 1)
                self.assertEqual(saved['context']['coverage']['searches'][-1]['tool'], 'search_online_tracks')
                self.assertEqual(saved['context']['tool_results'][-1]['fallback']['tool'], 'search_online_tracks')
                self.assertEqual(saved['context']['adjustment_candidates'], [response['data']['tracks'][0]['key']])
                self.assertTrue(any('单曲搜索找到 1 首' in e['message'] for e in public['progress']['diagnostics']))
                runtime.stop_state(row['run_id'], 'cancelled', '测试工具验证完成', row['worker_id'])

    def test_fallback_search_cannot_exceed_the_existing_search_budget(self):
        from backend.modules.music.agent import auth, service
        row = self.running({'source_mode':'discover'})
        with validation.library.database() as cursor:
            row = store.update(cursor, row, context=row['context'] | {
                'budget':row['context'].get('budget', {}) | {'search_rounds':4}})
        with patch.object(platforms.music, '_json', return_value={'code':405}), \
             patch.object(platforms.music, '_search') as shared:
            response = service.execute(auth.issue(row), 'search_online_playlists',
                {'provider':'netease','query':'日语'})
        self.assertEqual(response['error']['code'], 'BUDGET_EXHAUSTED')
        self.assertEqual(response['error']['budget'], 'search_rounds')
        self.assertEqual(service.current_run(row['run_id'])['context']['budget']['search_rounds'], 5)
        shared.assert_not_called()

    def test_local_input_limit_returns_completed_result_without_model_dispatch(self):
        from backend.modules.music.agent import service
        from backend.agents import config, gateway, store as agent_store
        with patch.object(config, 'engine', return_value='langgraph'):
            row = self.running({'target_count': 2})
        track = validation.library.TrackInput(title='已完成歌曲', artist='歌手', provider='netease', identifier='990',
            webpage_url='https://music.163.com/song?id=990', duration=180).model_dump() | {
            'key':'completed', 'source':{'kind':'personal','label':'个人库'},
            'analysis':{'features':{'vocal_role':'lead','language':'中文','scene_scores':{'放松':.9}},
                'evidence':{'fields':{f:{'confidence':.9} for f in ('vocal_role','language','scene_scores')}}},
            'validation':{'checked_at':time.time(),'identity':True,'playable':True,'full':True,'duration':180}}
        with validation.library.database() as cursor:
            row = store.update(cursor, row, context=row['context'] | {'candidates':[track]})
        with patch.object(model.ai, 'load_config', return_value={}), patch.object(gateway, 'chat') as dispatch:
            with self.assertRaises(budget.BudgetExceeded) as caught:
                model.complete(row['run_id'], [{'role':'user','content':'长输入'*20000}], decision=True)
            dispatch.assert_not_called()
        self.assertEqual(caught.exception.resource, 'model_input')
        runtime.handle_failure(row['run_id'], row['worker_id'], caught.exception)
        saved = service.current_run(row['run_id'])
        self.assertEqual(saved['status'], 'partial')
        self.assertEqual(saved['result']['tracks'][0]['key'], 'completed')
        self.assertEqual(saved['result']['gap']['count'], 1)
        self.assertIsNone(saved['context'].get('error'))
        self.assertFalse(saved['context'].get('model_stop'))
        self.assertEqual(saved['context']['completion']['resource'], 'model_input')
        self.assertEqual(saved['context'].get('model_requests', []), [])
        with validation.library.database() as cursor:
            task = agent_store.get(cursor, row['run_id'])
        self.assertEqual(task['status'], 'partial')
        self.assertEqual(task['result']['tracks'][0]['key'], 'completed')
        self.assertEqual(task['context']['completion']['resource'], 'model_input')
        self.assertFalse(task['context'].get('error'))

    def test_limit_without_qualified_tracks_preserves_completed_analysis(self):
        from backend.modules.music.agent import service
        for resource in ('tokens','network_requests','seconds','model_calls','no_progress','model_output'):
            with self.subTest(resource=resource):
                row = self.running()
                track = validation.library.TrackInput(title='已分析歌曲',artist='歌手',provider='netease',identifier='991',
                    webpage_url='https://music.163.com/song?id=991',duration=180).model_dump() | {
                    'key':'rejected','source':{'kind':'personal','label':'个人库'}, 'analysis':{'features':{},'evidence':{}}}
                with validation.library.database() as cursor:
                    row = store.update(cursor,row,context=row['context'] | {'candidates':[track]})
                runtime.handle_failure(row['run_id'],row['worker_id'],budget.BudgetExceeded('达到本次上限',resource))
                saved = service.current_run(row['run_id'])
                public = store.public(saved)
                self.assertEqual(saved['status'],'partial')
                self.assertEqual(saved['result']['tracks'],[])
                self.assertEqual(public['progress']['counts']['analyzed'],1)
                self.assertEqual(saved['result']['rejected'][0]['key'],'rejected')
                self.assertIsNone(public['progress']['error'])
                self.assertEqual(public['progress']['completion']['kind'],'limit')
                self.assertTrue(any(e['status']=='limited' for e in public['progress']['diagnostics']))

    def test_limit_during_parse_returns_empty_summary_and_respects_cancellation(self):
        from backend.modules.music.agent import service
        public,_,_ = self.create()
        row = runtime.claim(public['run_id'])
        runtime.handle_failure(row['run_id'],row['worker_id'],budget.BudgetExceeded('需求解析达到容量上限','model_input'))
        self.assertEqual(service.current_run(row['run_id'])['status'],'partial')
        row = self.running()
        with validation.library.database() as cursor:
            store.update(cursor,row,status='cancelled')
        runtime.handle_failure(row['run_id'],row['worker_id'],budget.BudgetExceeded('达到上限','tokens'))
        self.assertEqual(service.current_run(row['run_id'])['status'],'cancelled')

    def test_multicall_rejection_feedback_and_zero_counts_with_real_action_ledger(self):
        from backend.agents import config
        from backend.modules.music.agent import auth, service
        with patch.object(config, 'engine', return_value='langgraph'):
            row = self.running({'source_mode': 'discover'})
        calls = [{'function': {'name': 'search_online_playlists', 'arguments': json.dumps(args)}} for args in (
            {'provider': 'kugou', 'query': '日语', 'bad_parameter': True},
            {'provider': 'kugou', 'query': '日语'}, {'provider': 'qq', 'query': '日语'})]
        def call(token, name, args):
            return service.execute(token, name, args)
        with patch.object(runtime, 'pending_tool', return_value=None), \
             patch.object(model, 'complete', side_effect=[{'tool_calls': calls}, {'tool_calls': []}]) as planner, \
             patch.object(mcp.LocalClient, 'tools', return_value=[{'type':'function','function':{'name':t.name,'parameters':t.parameters}} for t in mcp.server._tool_manager.list_tools()]), \
             patch.object(mcp.LocalClient, 'call', lambda client, name, args: call(client.token, name, args)), \
             patch.object(platforms, 'search_playlists', return_value={'playlists': [], 'has_more': False}) as search, \
             patch.object(platforms.music, '_search', return_value=[]):
            runtime.execute_run(row, None)
        self.assertEqual([c.args[0] for c in search.call_args_list], ['kugou', 'qq'])
        observations = json.loads(planner.call_args_list[1].args[1][1]['content'])
        self.assertEqual(len(observations['provider_capabilities']), 3)
        self.assertTrue(any(r.get('error', {}).get('code') == 'INVALID_TOOL_ARGUMENTS' for r in observations['recent_tool_results']))
        with validation.library.database() as cursor:
            saved = store.get(cursor, row['run_id'])
            cursor.execute('SELECT COUNT(*) AS n FROM agent_actions WHERE task_id=%s', (row['run_id'],))
            self.assertEqual(cursor.fetchone()['n'], 2)
        self.assertEqual(store.public(saved)['progress']['counts'], {'candidates': 0, 'analyzed': 0, 'evaluated': 0, 'qualified': 0})

    def test_real_mcp_accepts_kugou_search_and_reports_business_error(self):
        row = self.running({'source_mode': 'discover'})
        from backend.modules.music.agent import auth
        with self.real_mcp_transport(), patch.object(platforms, 'search_playlists', side_effect=SourceFault(
                'SOURCE_BUSINESS_ERROR', '酷狗拒绝搜索请求', business_code=300)):
            result = mcp.LocalClient(auth.issue(row)).call('search_online_playlists', {'provider': 'kugou', 'query': '日语'})
        self.assertEqual(result['error']['code'], 'SOURCE_BUSINESS_ERROR')
        self.assertIn('酷狗', result['error']['message'])

    def test_completed_tool_is_replayed_after_checkpoint_interruption(self):
        from backend.agents import config
        from backend.modules.music.agent import service
        with patch.object(config, 'engine', return_value='langgraph'):
            row = self.running({'source_mode': 'discover'})
        response = {'tool_calls': [{'function': {'name': 'search_online_playlists',
                    'arguments': json.dumps({'provider': 'kugou', 'query': '日语'})}}]}
        record = runtime.record_attempt
        def interrupted(*args):
            record(*args)
            raise RuntimeError('simulated interruption after action commit')
        with patch.object(runtime, 'pending_tool', return_value=None), \
             patch.object(model, 'complete', side_effect=[response, {'tool_calls': []}]), \
             patch.object(mcp.LocalClient, 'tools', return_value=[{'type':'function','function':{'name':t.name,'parameters':t.parameters}} for t in mcp.server._tool_manager.list_tools()]), \
             patch.object(mcp.LocalClient, 'call', lambda client, name, args: service.execute(client.token, name, args)), \
             patch.object(platforms, 'search_playlists', return_value={'playlists': [], 'has_more': False}) as search:
            with patch.object(runtime, 'record_attempt', side_effect=interrupted):
                with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                    runtime.execute_run(row, None)
            runtime.execute_run(service.current_run(row['run_id']), None)
        self.assertEqual(search.call_count, 1)

    def test_cancelled_task_ignores_late_non_accounting_diagnostics(self):
        row = self.running()
        with validation.library.database() as cursor:
            row = store.update(cursor, row, status='cancelled')
        before = len(row['context']['diagnostics'])
        diagnostics.emit('lyrics', 'succeeded', run_id=row['run_id'])
        with validation.library.database() as cursor:
            saved = store.get(cursor, row['run_id'])
        self.assertEqual(len(saved['context']['diagnostics']), before)

    def test_nested_model_failure_remains_visible_in_finished_business_state(self):
        row = self.running()
        runtime.handle_failure(row['run_id'], row['worker_id'], diagnostics.unwrap(ExceptionGroup(
            'transport', [ExceptionGroup('session', [ModelFault('模型协议错误，已停止调用')])])) )
        with validation.library.database() as cursor:
            saved = store.get(cursor, row['run_id'])
        self.assertEqual(saved['context']['error']['code'], 'MODEL_STOP')
        self.assertIn('模型协议错误', store.public(saved)['progress']['message'])
