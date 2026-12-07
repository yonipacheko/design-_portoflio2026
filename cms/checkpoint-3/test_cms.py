import base64
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs

from itsdangerous import TimestampSigner
from starlette.testclient import TestClient
from app import create_app, ALLOWED_USER, scoped_case_study
from store import Store, rendering
from supabase_client import SupabaseError

SECRET = 'test-fixture-signing-key-not-used-by-the-preview'
BASE = 'http://127.0.0.1:4194'


class CMSTests(unittest.TestCase):
    def setUp(self):
        self.live_catalog = patch.object(rendering, '_live_catalog', return_value=rendering.CATALOG)
        self.live_catalog.start()
        rendering._cached_catalog = None
        rendering._catalog_expires = 0
        self.folder = tempfile.TemporaryDirectory()
        self.database = Path(self.folder.name) / 'content.sqlite3'
        self.app = create_app(self.database, {'CMS_SESSION_SECRET': SECRET})
        self.client = TestClient(self.app, base_url=BASE)
        self.store = self.app.state.store

    def tearDown(self):
        self.client.close()
        self.folder.cleanup()
        self.live_catalog.stop()

    def test_editor_catalog_includes_main_portfolio_case_studies(self):
        self.authenticate()
        projects = self.client.get('/api/versions').json()['projects']
        top_up = next(project for project in projects if project['number'] == '04')
        self.assertEqual(top_up['caseStudyUrl'], rendering.PUBLIC_PORTFOLIO + '/project-04.html')
        self.assertEqual(top_up['image'], rendering.PUBLIC_PORTFOLIO + '/assets/topup-picture-1.png')

    def test_editor_catalog_reflects_new_main_portfolio_project(self):
        self.authenticate()
        future = dict(rendering.CATALOG['04'], number='08', title='Future case study',
                      caseStudyUrl=rendering.PUBLIC_PORTFOLIO + '/project-08.html')
        with patch.object(rendering, '_live_catalog', return_value={'08': future}):
            rendering._cached_catalog = None
            projects = self.client.get('/api/versions').json()['projects']
        self.assertIn('08', [project['number'] for project in projects])

    def authenticate(self, user_id=ALLOWED_USER):
        sid = self.store.session(user_id)
        encoded = base64.b64encode(json.dumps({'sid': sid}).encode())
        cookie = TimestampSigner(SECRET).sign(encoded).decode()
        self.client.cookies.set('portfolio_cms', cookie)
        user = self.store.identity(sid)
        return {'Origin': BASE, 'X-CSRF-Token': user['csrf']}

    def test_signed_out_editor_and_mutations_are_protected(self):
        self.assertEqual(self.client.get('/admin', follow_redirects=False).status_code, 303)
        for url in ['/api/me', '/api/versions', '/admin/preview/fintech', '/admin/preview/fintech/projects.js']:
            self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.post('/api/versions/fintech/publish', json={'revision': 1}).status_code, 401)
        self.assertEqual(self.client.get('/auth/github').status_code, 503)
        self.assertIn('setup is pending', self.client.get('/admin/login').text)

    def test_only_owner_identity_can_edit(self):
        self.authenticate(user_id=123)
        self.assertEqual(self.client.get('/api/versions').status_code, 401)

    def test_csrf_and_origin_are_required(self):
        headers = self.authenticate()
        url = '/api/versions/fintech/publish'
        self.assertEqual(self.client.post(url, json={'revision': 1}).status_code, 403)
        self.assertEqual(self.client.post(url, headers={**headers, 'Origin': 'https://other.example'}, json={'revision': 1}).status_code, 403)
        self.assertEqual(self.store.get('fintech')['revision'], 1)

    def test_save_preview_publish_and_restart(self):
        headers = self.authenticate()
        old_page = self.client.get('/for/fintech').text
        draft = deepcopy(rendering.SEED)
        draft['headline'] = 'A newly saved design message'
        draft['project_ids'] = ['07', '06']
        draft['internal_name'] = 'PRIVATE CLIENT TARGET'
        result = self.client.post('/api/versions/fintech/save', headers=headers, json={'draft': draft, 'revision': 1})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()['has_changes'])
        self.assertEqual(self.client.get('/for/fintech').text, old_page)
        self.assertIn(draft['headline'], self.client.get('/admin/preview/fintech').text)
        self.assertNotIn('PRIVATE CLIENT TARGET', self.client.get('/admin/preview/fintech').text)
        # Reopening the persisted store must preserve both snapshots.
        self.assertEqual(Store(self.database).get('fintech')['draft'], draft)
        result = self.client.post('/api/versions/fintech/publish', headers=headers, json={'revision': 2})
        self.assertEqual(result.status_code, 200)
        page = self.client.get('/for/fintech').text
        self.assertIn(draft['headline'], page)
        self.assertNotIn('PRIVATE CLIENT TARGET', page)
        payload = self.client.get('/for/fintech/projects.js').text
        selected = json.loads(payload.split(' = ', 1)[1].rstrip(';\n'))
        self.assertEqual([p['number'] for p in selected], ['07', '06'])
        self.assertEqual([p['caseStudyUrl'] for p in selected], ['/for/fintech/project-07.html', '/for/fintech/project-06.html'])

    def test_save_and_publish_more_than_three_projects(self):
        headers = self.authenticate()
        ids = ['01', '02', '03', '04', '05']
        draft = dict(rendering.SEED, project_ids=ids)
        saved = self.client.post('/api/versions/fintech/save', headers=headers,
                                 json={'draft': draft, 'revision': 1})
        self.assertEqual(saved.status_code, 200)
        published = self.client.post('/api/versions/fintech/publish', headers=headers,
                                     json={'revision': 2})
        self.assertEqual(published.status_code, 200)
        payload = self.client.get('/for/fintech/projects.js').text
        projects = json.loads(payload.split(' = ', 1)[1].rstrip(';\n'))
        self.assertEqual([project['number'] for project in projects], ids)

    def test_stale_publish_is_rejected(self):
        headers = self.authenticate()
        draft = dict(rendering.SEED, headline='Another tab changed this')
        self.store.save('fintech', draft, 1)
        self.assertEqual(self.client.post('/api/versions/fintech/publish', headers=headers, json={'revision': 1}).status_code, 409)
        self.assertEqual(self.store.get('fintech')['published'], rendering.SEED)

    def test_editor_text_does_not_execute_or_break_rendering(self):
        headers = self.authenticate()
        draft = dict(rendering.SEED, headline=r'<script>alert(1)</script> \g<1>', intro='Text with <markup> & quotes')
        result = self.client.post('/api/versions/fintech/save', headers=headers, json={'draft': draft, 'revision': 1})
        self.assertEqual(result.status_code, 200)
        html = self.client.get('/admin/preview/fintech').text
        self.assertIn('&lt;script&gt;', html)
        self.assertIn('\\g&lt;1&gt;', html)
        self.assertNotIn('<script>alert(1)</script>', html)

    def test_published_slug_and_project_rules(self):
        headers = self.authenticate()
        for patch in ({'slug': 'another-slug'}, {'project_ids': []}, {'project_ids': ['01', '01']}, {'project_ids': ['99']}):
            draft = dict(rendering.SEED, **patch)
            self.assertEqual(self.client.post('/api/versions/fintech/save', headers=headers, json={'draft': draft, 'revision': 1}).status_code, 400)

    def test_logout_revokes_session(self):
        headers = self.authenticate()
        cookie = self.client.cookies.get('portfolio_cms')
        self.assertEqual(self.client.post('/api/logout', headers=headers, json={}).status_code, 200)
        self.client.cookies.set('portfolio_cms', cookie)
        self.assertEqual(self.client.get('/api/versions').status_code, 401)

    def test_tailored_pages_do_not_expose_general_portfolio(self):
        for name in ['', 'index.html', 'project-06.html', 'content.js', 'local-content.sqlite3']:
            response = self.client.get('/' + name)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn('View the general portfolio', response.text)
        missing = self.client.get('/for/not-a-version')
        self.assertEqual(missing.status_code, 404)
        self.assertNotIn('href=', missing.text)
        for name in ['styles.css', 'analytics.js']:
            self.assertEqual(self.client.get('/' + name).content, (rendering.PORTFOLIO / name).read_bytes())
        self.assertEqual(self.client.get('/for/fintech').status_code, 200)
        self.assertEqual(self.client.get('/for/fintech/index.html').status_code, 200)
        self.assertEqual(self.client.get('/for/fintech/projects.js').status_code, 200)

    def test_only_selected_case_studies_open_inside_version(self):
        with patch('app.scoped_case_study', return_value='<html><h1>Selected case</h1></html>') as case:
            selected = self.client.get('/for/fintech/project-03.html')
            self.assertEqual(selected.status_code, 200)
            self.assertIn('Selected case', selected.text)
            case.assert_called_once_with('fintech', 'project-03.html')
            self.assertEqual(self.client.get('/for/fintech/project-03-ai.html').status_code, 200)
            self.assertEqual(self.client.get('/for/fintech/project-06.html').status_code, 404)
            self.assertEqual(self.client.get('/for/fintech/project-03.css').status_code, 404)

    def test_case_study_navigation_stays_in_version(self):
        class CaseResponse:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def geturl(self): return rendering.PUBLIC_PORTFOLIO + '/project-03.html'
            def read(self, limit):
                return (b'<html><link rel="stylesheet" href="./project-03.css">'
                        b'<a href="./index.html#work">Work</a>'
                        b'<a href="./project-05.html">Next</a>'
                        b'<a href="https://fernando-product-design-portfolio.vercel.app/project-03-ai.html">AI</a>'
                        b'<img src="./assets/case-03-hero.png"></html>')
        with patch('app.urlopen', return_value=CaseResponse()):
            html = scoped_case_study('fintech', 'project-03.html')
        self.assertIn('href="/for/fintech/index.html#work"', html)
        self.assertIn('href="/for/fintech/project-05.html"', html)
        self.assertIn('href="/for/fintech/project-03-ai.html"', html)
        self.assertIn('href="https://fernando-product-design-portfolio.vercel.app/project-03.css"', html)
        self.assertIn('src="https://fernando-product-design-portfolio.vercel.app/assets/case-03-hero.png"', html)

    def test_saved_version_keeps_case_links_scoped_if_database_is_unavailable(self):
        with patch.object(self.store, 'get', side_effect=SupabaseError('offline')):
            payload = self.client.get('/for/twoday/projects.js')
            self.assertEqual(payload.status_code, 200)
            projects = json.loads(payload.text.split(' = ', 1)[1].rstrip(';\n'))
            self.assertTrue(all(p['caseStudyUrl'].startswith('/for/twoday/') for p in projects))
            with patch('app.scoped_case_study', return_value='<html>Selected case</html>'):
                self.assertEqual(self.client.get('/for/twoday/project-03.html').status_code, 200)
            self.assertEqual(self.client.get('/for/twoday/project-04.html').status_code, 404)

    def test_github_request_uses_state_and_pkce(self):
        app = create_app(self.database, {'CMS_SESSION_SECRET': SECRET, 'GITHUB_CLIENT_ID': 'fixture-client', 'GITHUB_CLIENT_SECRET': 'fixture-secret'})
        with TestClient(app, base_url=BASE) as client:
            response = client.get('/auth/github', follow_redirects=False)
            self.assertEqual(response.status_code, 302)
            params = parse_qs(urlsplit(response.headers['location']).query)
            self.assertIn('state', params)
            self.assertIn('code_challenge', params)
            self.assertEqual(params['code_challenge_method'], ['S256'])
            self.assertNotIn('repo', params.get('scope', []))
            self.assertIn('httponly', response.headers['set-cookie'].lower())


if __name__ == '__main__':
    unittest.main()
