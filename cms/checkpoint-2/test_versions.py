import json
from io import BytesIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import server


class VersionsTest(unittest.TestCase):
    def setUp(self):
        self.live_catalog = patch.object(server, '_live_catalog', return_value=server.CATALOG)
        self.live_catalog.start()
        server._cached_catalog = None
        server._catalog_expires = 0

    def tearDown(self):
        self.live_catalog.stop()

    def test_seed_preserves_saved_data_on_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'content.sqlite3'
            with patch.object(server, 'DATABASE', database):
                server.initialize()
                updated = dict(server.SEED, headline='Saved headline')
                with sqlite3.connect(database) as db:
                    db.execute('UPDATE versions SET content=? WHERE slug=?', (json.dumps(updated), 'fintech'))
                server.initialize()
                self.assertEqual(server.load_version('fintech')['headline'], 'Saved headline')
                self.assertIsNone(server.load_version("' OR 1=1 --"))

    def test_project_selection_is_exact_and_ordered(self):
        projects = json.loads(server.selected_projects(server.SEED).decode().split(' = ', 1)[1].rstrip(';\n'))
        self.assertEqual([p['number'] for p in projects], ['01', '03', '05'])
        self.assertTrue(all(p['caseStudyUrl'].startswith(server.PUBLIC_PORTFOLIO + '/project-') for p in projects))

    def test_live_catalog_adds_new_portfolio_projects_and_keeps_fallback(self):
        new_project = dict(server.CATALOG['04'], number='08', title='New live project',
                           caseStudyUrl=server.PUBLIC_PORTFOLIO + '/project-08.html')
        with patch.object(server, '_live_catalog', return_value={'08': new_project}):
            server._cached_catalog = None
            available = server.catalog()
        self.assertEqual(available['08']['title'], 'New live project')
        self.assertIn('04', available)

    def test_live_catalog_falls_back_when_portfolio_is_unavailable(self):
        with patch.object(server, '_live_catalog', side_effect=OSError('offline')):
            server._cached_catalog = None
            available = server.catalog()
        self.assertIn('04', available)
        self.assertEqual(available['04']['caseStudyUrl'], server.PUBLIC_PORTFOLIO + '/project-04.html')

    def test_top_up_is_selectable_and_opens_on_main_portfolio(self):
        content = dict(server.SEED, project_ids=['04'])
        server.validate(content)
        project = json.loads(server.selected_projects(content).decode().split(' = ', 1)[1].rstrip(';\n'))[0]
        self.assertEqual(project['image'], server.PUBLIC_PORTFOLIO + '/assets/topup-picture-1.png')
        self.assertEqual(project['caseStudyUrl'], server.PUBLIC_PORTFOLIO + '/project-04.html')

    def test_live_catalog_parses_project_script_without_running_it(self):
        script = ('// Main portfolio cards\nwindow.portfolioProjects = ['
                  + '{number: "04", title: "The top-up card", category: "Content and interaction design", '
                  + 'description: "Case study", image: "./assets/topup-picture-1.png", '
                  + 'imageAlt: "Final card", imageClass: "project-image-four", '
                  + 'caseStudyUrl: "./project-04.html"}];')

        class Response(BytesIO):
            def geturl(self):
                return server.CATALOG_URL

        with patch.object(server, 'urlopen', return_value=Response(script.encode())):
            live = server._live_catalog()
        self.assertEqual(live['04']['number'], '04')
        self.assertEqual(live['04']['caseStudyUrl'], server.PUBLIC_PORTFOLIO + '/project-04.html')
        with self.assertRaises(ValueError):
            server._public_url('https://other.example/asset.png', 'assets/')

    def test_invalid_selections_are_rejected(self):
        for ids in ([], ['01', '01'], ['99']):
            with self.assertRaises(ValueError):
                server.validate(dict(server.SEED, project_ids=ids))

    def test_more_than_three_available_projects_are_allowed(self):
        ids = ['01', '02', '03', '05', '07']
        content = server.validate(dict(server.SEED, project_ids=ids))
        projects = json.loads(server.selected_projects(content).decode().split(' = ', 1)[1].rstrip(';\n'))
        self.assertEqual([project['number'] for project in projects], ids)

    def test_content_escapes_markup_and_omits_private_name(self):
        content = dict(server.SEED, headline='<script>alert(1)</script>', internal_name='PRIVATE TARGET LABEL')
        html = server.render(content).decode()
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('PRIVATE TARGET LABEL', html)
        self.assertIn('src="/for/fintech/projects.js"', html)


if __name__ == '__main__':
    unittest.main()
