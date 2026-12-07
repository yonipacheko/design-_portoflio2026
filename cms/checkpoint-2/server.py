"""Checkpoint 2: a localhost-only proof of saved portfolio versions.

No admin/write HTTP endpoints. SQLite is a local development store, not a
production storage choice for Vercel's ephemeral functions.
"""
from pathlib import Path
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlsplit, unquote
from urllib.request import Request, urlopen
from html import escape
import ast
import argparse
import json
import logging
import re
import sqlite3
import threading
import time

ROOT = Path(__file__).resolve().parent
PORTFOLIO = ROOT.parents[1] / 'dist'
DATABASE = ROOT / 'local-content.sqlite3'
PROJECTS = json.loads((ROOT / 'projects.json').read_text())
PUBLIC_PORTFOLIO = 'https://fernando-product-design-portfolio.vercel.app'
CATALOG_URL = PUBLIC_PORTFOLIO + '/content.js'
_catalog_lock = threading.Lock()
_cached_catalog = None
_catalog_expires = 0.0


def _public_url(value, prefix):
    if not isinstance(value, str):
        raise ValueError('Invalid portfolio asset path')
    path = value.removeprefix('./').removeprefix('/')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]*', path) or '..' in path.split('/'):
        raise ValueError('Invalid portfolio asset path')
    if not path.startswith(prefix):
        raise ValueError('Unexpected portfolio asset path')
    return PUBLIC_PORTFOLIO + '/' + path


def _normalize_projects(projects):
    if not isinstance(projects, list) or not 1 <= len(projects) <= 100:
        raise ValueError('Invalid portfolio project list')
    result = {}
    fields = ('number', 'title', 'category', 'description', 'imageAlt', 'imageClass')
    for item in projects:
        if not isinstance(item, dict) or any(not isinstance(item.get(field), str) for field in fields):
            raise ValueError('Invalid portfolio project')
        number = item['number']
        if not re.fullmatch(r'[0-9]{2}', number) or number in result:
            raise ValueError('Invalid portfolio project number')
        if not item.get('caseStudyUrl'):
            continue  # The homepage can show work whose case study is not ready yet.
        project = {field: item[field][:1000] for field in fields}
        project['number'] = number
        project['image'] = _public_url(item.get('image'), 'assets/')
        project['caseStudyUrl'] = _public_url(item['caseStudyUrl'], 'project-')
        if not project['caseStudyUrl'].endswith('.html'):
            raise ValueError('Invalid case study path')
        result[number] = project
    if not result:
        raise ValueError('No available portfolio case studies')
    return result


def _quote_object_keys(source):
    """Turn a JS object literal into a Python literal without executing JS."""
    out, quote, escaped, index = [], None, False, 0
    while index < len(source):
        char = source[index]
        if quote:
            out.append(char)
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
            out.append(char)
        elif char in '{,':
            out.append(char)
            start = index + 1
            key_start = start
            while key_start < len(source) and source[key_start].isspace():
                key_start += 1
            match = re.match(r'[A-Za-z_][A-Za-z0-9_]*', source[key_start:])
            if match:
                key_end = key_start + len(match.group())
                colon = key_end
                while colon < len(source) and source[colon].isspace():
                    colon += 1
                if colon < len(source) and source[colon] == ':':
                    out.extend((source[start:key_start], repr(match.group()), source[key_end:colon + 1]))
                    index = colon
        else:
            out.append(char)
        index += 1
    return ''.join(out)


def _live_catalog():
    request = Request(CATALOG_URL, headers={'Accept': 'text/javascript'})
    with urlopen(request, timeout=2.5) as response:
        if response.geturl() != CATALOG_URL:
            raise ValueError('Unexpected portfolio catalog redirect')
        source = response.read(256_001)
    if len(source) > 256_000:
        raise ValueError('Portfolio catalog is too large')
    script = source.decode('utf-8-sig')
    match = re.fullmatch(r'(?:\s|//[^\n]*\n)*window\.portfolioProjects\s*=\s*(\[.*\])\s*;\s*', script, re.S)
    if not match:
        raise ValueError('Portfolio catalog has an unexpected format')
    return _normalize_projects(ast.literal_eval(_quote_object_keys(match.group(1))))


# Keep a bundled copy so editing still works if the main site cannot be reached.
CATALOG = _normalize_projects(PROJECTS)


def catalog():
    global _cached_catalog, _catalog_expires
    now = time.monotonic()
    if _cached_catalog is not None and now < _catalog_expires:
        return _cached_catalog
    with _catalog_lock:
        now = time.monotonic()
        if _cached_catalog is not None and now < _catalog_expires:
            return _cached_catalog
        try:
            live = _live_catalog()
            # Retain bundled entries used by existing saved versions.
            _cached_catalog = {**live, **{key: value for key, value in CATALOG.items() if key not in live}}
            _catalog_expires = now + 30
        except (OSError, ValueError, SyntaxError, UnicodeError) as error:
            logging.getLogger('cms.catalog').warning('Using bundled portfolio catalog (%s)', type(error).__name__)
            _cached_catalog = _cached_catalog or CATALOG
            _catalog_expires = now + 10
    return _cached_catalog


SEED = {
    'slug': 'fintech',
    'internal_name': 'Fintech opportunities',
    'headline': 'Making complex financial products feel simple.',
    'intro': 'I’m Fernando, a product designer connecting clarity, trust and useful interactions in financial services.',
    'project_ids': ['01', '03', '05'],
}


def validate(content):
    if not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', content['slug']):
        raise ValueError('Invalid version slug')
    if not 1 <= len(content['headline']) <= 150 or not 1 <= len(content['intro']) <= 500:
        raise ValueError('Headline or intro length is invalid')
    ids = content['project_ids']
    if not ids or len(set(ids)) != len(ids) or any(i not in catalog() for i in ids):
        raise ValueError('Choose at least one distinct available case study')
    return content


def initialize():
    validate(SEED)
    with sqlite3.connect(DATABASE) as db:
        db.execute('CREATE TABLE IF NOT EXISTS versions (slug TEXT PRIMARY KEY, content TEXT NOT NULL)')
        db.execute('INSERT OR IGNORE INTO versions VALUES (?, ?)', (SEED['slug'], json.dumps(SEED)))


def load_version(slug):
    with sqlite3.connect(DATABASE) as db:
        row = db.execute('SELECT content FROM versions WHERE slug = ?', (slug,)).fetchone()
    return validate(json.loads(row[0])) if row else None


def render(content):
    """Use the original template without modifying the source portfolio."""
    html = (PORTFOLIO / 'index.html').read_text()
    html = html.replace('<body>', '<body class="tailored-page">', 1)
    html = re.sub(r'<title>.*?</title>', lambda _: '<title>' + escape(content['headline']) + ' — Fernando</title>', html, count=1)
    html = re.sub(r'<meta name="description"[^>]*>', lambda _: '<meta name="description" content="' + escape(content['intro'], quote=True) + '" />', html, count=1)
    html = re.sub(r'<h1 id="hero-title">.*?</h1>', lambda _: '<h1 id="hero-title">' + escape(content['headline']) + '</h1>', html, count=1)
    html = re.sub(r'<div class="hero-copy">.*?</div>', lambda _: '<div class="hero-copy"><p>' + escape(content['intro']) + '</p></div>', html, count=1, flags=re.S)
    html = html.replace('Design work across financial apps, trading flows, product systems, and critical moments of clarity.', 'A selection of my work in financial products, systems, and service experiences.')
    html = html.replace('href="./', 'href="/').replace('src="./', 'src="/')
    html = html.replace('src="/content.js"', 'src="/for/' + content['slug'] + '/projects.js"', 1)
    html = html.replace('</head>', '<meta name="robots" content="noindex" /><style>.tailored-page .hero h1{font-size:clamp(2.8rem,7vw,7rem);line-height:1.05;letter-spacing:-.055em;max-width:1100px;overflow-wrap:break-word}.checkpoint-note{position:fixed;bottom:8px;right:8px;z-index:100;margin:0;padding:7px 12px;border-radius:6px;background:#e9eee2;color:#344d3c;font:11px/1.6 Arial,sans-serif;text-align:center;max-width:calc(100vw - 16px);pointer-events:none}</style></head>', 1)
    html = html.replace('<main id="main">', '<main id="main"><p class="checkpoint-note">Checkpoint 2 · Saved local version · Not published</p>', 1)
    return html.encode()


def selected_projects(content):
    projects = []
    available = catalog()
    for key in content['project_ids']:
        project = dict(available[key])
        project['caseStudyUrl'] = '/for/' + content['slug'] + '/' + project['caseStudyUrl'].rsplit('/', 1)[-1]
        projects.append(project)
    return ('window.portfolioProjects = ' + json.dumps(projects, ensure_ascii=True) + ';\n').encode()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PORTFOLIO), **kwargs)

    def respond(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def route(self):
        path = unquote(urlsplit(self.path).path)
        match = re.fullmatch(r'/for/([a-z0-9]+(?:-[a-z0-9]+)*)(/projects\.js)?/?', path)
        if path.startswith('/for/'):
            content = load_version(match[1]) if match else None
            if not content:
                self.respond(b'<!doctype html><title>Version unavailable</title><h1>This portfolio version is unavailable.</h1><a href="/">View Fernando\xe2\x80\x99s portfolio</a>', 'text/html; charset=utf-8', 404)
            elif match[2]:
                self.respond(selected_projects(content), 'text/javascript; charset=utf-8')
            else:
                self.respond(render(content), 'text/html; charset=utf-8')
            return True
        return False

    def do_GET(self):
        if not self.route():
            super().do_GET()

    def do_HEAD(self):
        if not self.route():
            super().do_HEAD()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=4193)
    args = parser.parse_args()
    initialize()
    print(f'Local preview: http://127.0.0.1:{args.port}/for/fintech', flush=True)
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
