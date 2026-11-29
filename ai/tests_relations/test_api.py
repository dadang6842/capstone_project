import tempfile
import unittest
from collections import Counter
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from knowledge_relations import RelationConfig, RelationService
from knowledge_relations.api import create_app,register_relations
from knowledge_relations.core import save_json
from test_service import FakeProvider,documents


class GroupTitleProvider:
    model = 'test-titles'
    namespace = 'test'

    def __init__(self):
        self.calls = []
        self.fail = False

    def titles(self, groups, *, deadline):
        self.calls.append(groups)
        if self.fail:
            raise TimeoutError()
        return [{'groupId':group['groupId'], 'title':'작업 기록 관리'} for group in groups]


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.provider=FakeProvider()
        self.title_provider = GroupTitleProvider()
        self.service=RelationService(self.tmp.name,provider_factory=lambda s:self.provider,
                                     title_provider=self.title_provider)
        self.app=create_app(service=self.service,internal_key='test-key',enabled=True)
        self.client=TestClient(self.app)
        self.headers={'X-Internal-Api-Key':'test-key'}
        self.body={'ownerId':'42','revision':1,'documents':documents()}
    def tearDown(self):
        self.client.close();self.tmp.cleanup()
    def post(self,path,body):
        return self.client.post(path,json=body,headers=self.headers)

    def test_sync_and_read(self):
        result=self.post('/v2/relation-index/sync',self.body)
        self.assertEqual(result.status_code,200)
        graph=self.post('/v2/relations',{'ownerId':'42','snapshotId':result.json()['snapshotId']})
        self.assertEqual(graph.status_code,200)
        self.assertEqual(len(graph.json()['nodes']),4)

    def test_group_titles_match_nodes_and_reuse_unchanged_members(self):
        sync = self.post('/v2/relation-index/sync',self.body).json()
        self.assertNotIn('groups',sync)
        graph = self.post('/v2/relations',{'ownerId':'42','snapshotId':sync['snapshotId']}).json()
        expected = Counter(n['groupId'] for n in graph['nodes'] if n['groupId'])
        self.assertTrue(expected)
        self.assertEqual({g['groupId']:g['documentCount'] for g in graph['groups']},expected)
        self.assertEqual([g['groupId'] for g in graph['groups']],
                         [f'group-{i}' for i in range(1,len(expected)+1)])
        self.assertTrue(all(g['title'] == '작업 기록 관리' for g in graph['groups']))
        self.assertTrue(all(set(g) == {'groupId','title','documentCount'} for g in graph['groups']))
        self.assertEqual(len(self.title_provider.calls),1)
        newer = self.post('/v2/relation-index/sync',dict(self.body,revision=2)).json()
        self.assertEqual(newer['apiCalls'],[])
        self.assertEqual(len(self.title_provider.calls),1)
        edited = [dict(doc,version=2,content=doc['content']+' 후속 단계') for doc in self.body['documents']]
        result = self.post('/v2/relation-index/sync',dict(self.body,revision=3,documents=edited))
        self.assertEqual(result.status_code,200)
        self.assertEqual(len(self.title_provider.calls),2)

    def test_title_generation_reads_all_members_and_refreshes_old_snapshot(self):
        docs = documents(6)
        for doc in docs:
            doc['content'] += '가' * 150
        service = RelationService(self.tmp.name,provider_factory=lambda scope:self.provider,
                                  title_provider=self.title_provider,config=RelationConfig(neighbors=5))

        def embed(texts, model, *, deadline):
            return [[1., 0.] for _ in texts], {}

        with patch.object(self.provider,'embed',side_effect=embed):
            result = service.sync('42',1,docs)
            self.assertEqual(result['counts']['groups'],1)
            requested_docs = self.title_provider.calls[0][0]['documents']
            self.assertEqual(requested_docs,[{'title':doc['title'],'excerpt':doc['content'][:120]}
                                             for doc in docs])
            scope = service._scope('42')
            state = service._state(scope)
            state['titleKey'] = 'legacy'
            save_json(service._folder(scope) / 'state.json',state)
            refreshed = service.sync('42',1,docs)
            self.assertFalse(refreshed['reused'])
            self.assertEqual(refreshed['apiCalls'],[])
            self.assertEqual(len(self.title_provider.calls),1)

    def test_title_timeout_still_publishes_graph_with_null_titles(self):
        self.title_provider.fail = True
        with self.assertLogs('knowledge_relations.service',level='WARNING') as logs:
            sync = self.post('/v2/relation-index/sync',self.body)
        self.assertEqual(sync.status_code,200)
        graph = self.post('/v2/relations',{'ownerId':'42','snapshotId':sync.json()['snapshotId']})
        self.assertEqual(graph.status_code,200)
        self.assertTrue(graph.json()['groups'])
        self.assertTrue(all(g['title'] is None for g in graph.json()['groups']))
        for group in graph.json()['groups']:
            self.assertEqual(set(group),{'groupId','title','documentCount'})
            self.assertTrue(any(f"groupId={group['groupId']} reason=timeout" in line for line in logs.output))
        self.assertEqual(len(self.title_provider.calls),1)

    def test_title_failures_distinguish_abstention_invalid_title_and_missing_result(self):
        cases = [
            (lambda group: [{'groupId':group['groupId'], 'title':None}], 'no_shared_topic'),
            (lambda group: [{'groupId':group['groupId'], 'title':'제목' * 17}], 'invalid_title'),
            (lambda group: [{'groupId':group['groupId']}], 'invalid_response'),
            (lambda group: [], 'invalid_response'),
        ]
        for revision, (reply, reason) in enumerate(cases, 1):
            def titles(groups, *, deadline):
                return [row for group in groups for row in reply(group)]
            with self.subTest(reason=reason), patch.object(self.title_provider,'titles',side_effect=titles):
                body = dict(self.body,revision=revision)
                with self.assertLogs('knowledge_relations.service',level='WARNING') as logs:
                    sync = self.post('/v2/relation-index/sync',body)
                self.assertEqual(sync.status_code,200)
                graph = self.post('/v2/relations',{'ownerId':'42','snapshotId':sync.json()['snapshotId']}).json()
                self.assertTrue(graph['groups'])
                for group in graph['groups']:
                    self.assertIsNone(group['title'])
                    self.assertTrue(any(f"groupId={group['groupId']} reason={reason}" in line
                                        for line in logs.output))

    def test_legacy_snapshot_returns_three_group_fields_without_model_calls(self):
        sync = self.post('/v2/relation-index/sync',self.body).json()
        scope = self.service._scope('42')
        state = self.service._state(scope)
        calls = len(self.title_provider.calls)
        for group in state['graph']['groups']:
            group.update(displayTitle='임시 표시값',titleFailureReason='timeout')
        path = self.service._folder(scope) / 'state.json'
        request = {'ownerId':'42','snapshotId':sync['snapshotId']}
        save_json(path,state)
        graph = self.post('/v2/relations',request).json()
        self.assertTrue(graph['groups'])
        for group in graph['groups']:
            self.assertEqual(set(group),{'groupId','title','documentCount'})
            self.assertEqual(group['title'],'작업 기록 관리')
        state['graph'].pop('groups')
        save_json(path,state)
        graph = self.post('/v2/relations',request).json()
        self.assertTrue(graph['groups'])
        self.assertTrue(all(g['title'] is None for g in graph['groups']))
        self.assertEqual(len(self.title_provider.calls),calls)

    def test_isolates_do_not_require_a_title_call(self):
        sync = self.post('/v2/relation-index/sync',dict(self.body,documents=documents(1))).json()
        graph = self.post('/v2/relations',{'ownerId':'42','snapshotId':sync['snapshotId']}).json()
        self.assertEqual(graph['groups'],[])
        self.assertIsNone(graph['nodes'][0]['groupId'])
        self.assertEqual(self.title_provider.calls,[])

    def test_auth_required(self):
        self.assertEqual(self.client.post('/v2/relation-index/sync',json=self.body).status_code,401)
        self.assertEqual(self.client.post('/v2/relation-index/sync',json=self.body,
                         headers={'X-Internal-Api-Key':'wrong'}).status_code,401)

    def test_owner_and_revision_types(self):
        for patch in ({'ownerId':42},{'revision':True},{'revision':0},{'extra':'x'}):
            self.assertEqual(self.post('/v2/relation-index/sync',dict(self.body,**patch)).status_code,422)

    def test_stale_snapshot(self):
        result=self.post('/v2/relation-index/sync',self.body).json()
        self.post('/v2/relation-index/sync',dict(self.body,revision=2,documents=[]))
        graph=self.post('/v2/relations',{'ownerId':'42','snapshotId':result['snapshotId']})
        self.assertEqual(graph.status_code,409)

    def test_failed_sync_is_not_empty_success(self):
        self.provider.fail_at=1
        response=self.post('/v2/relation-index/sync',self.body)
        self.assertEqual(response.status_code,502)
        self.assertEqual(response.json()['detail']['code'],'RELATION_SYNC_FAILED')

    def test_disabled_by_default(self):
        client=TestClient(create_app(enabled=False))
        self.assertFalse(client.get('/health').json()['relationsEnabled'])
        self.assertEqual(client.post('/v2/relations',json={}).status_code,404)
        client.close()

    def test_existing_routes_preserved_and_registration_idempotent(self):
        app=FastAPI()
        @app.post('/v2/analyses')
        def generation():return {'existing':'generation'}
        @app.post('/revisions')
        def revision():return {'existing':'revision'}
        register_relations(app,service=self.service,internal_key='test-key',enabled=True)
        count=len(app.openapi()['paths'])
        register_relations(app,service=self.service,internal_key='test-key',enabled=True)
        self.assertEqual(len(app.openapi()['paths']),count)
        with TestClient(app) as client:
            self.assertEqual(client.post('/v2/analyses').json(),{'existing':'generation'})
            self.assertEqual(client.post('/revisions').json(),{'existing':'revision'})
            self.assertIn('/v2/relations',app.openapi()['paths'])

    def test_one_owner_cannot_read_another_snapshot(self):
        result=self.post('/v2/relation-index/sync',self.body).json()
        response=self.post('/v2/relations',{'ownerId':'different','snapshotId':result['snapshotId']})
        self.assertEqual(response.status_code,404)

    def test_conflicting_existing_relation_route_is_not_overwritten(self):
        app=FastAPI()
        @app.post('/v2/relations')
        def existing():return {'existing':True}
        with self.assertRaises(RuntimeError):
            register_relations(app,service=self.service,internal_key='test-key',enabled=True)


if __name__=='__main__':unittest.main()
