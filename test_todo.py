import argparse
import glob
import importlib.util
import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import traceback
from contextlib import closing
from html.parser import HTMLParser

APP_FILES = ('app.py', 'templates', 'static')
SEVERITY_ORDER = {'critical': 0, 'major': 1, 'minor': 2}
CATEGORIES = ('smoke', 'auth', 'access', 'xss', 'parsing', 'validation')
PASSWORD = 'pw-Test-12345'
REDIRECTS = (301, 302, 303, 307, 308)

ROUTES = {
    'home': '/',
    'register': '/register',
    'login': '/login',
    'logout': '/logout',
    'add_task': '/add',
    'delete_task': '/delete/{task_id}',
    'toggle_item': '/toggle/{task_id}/{item_id}',
}


class Fail(Exception):
    def __init__(self, msg, server_errors=()):
        super().__init__(msg)
        self.server_errors = list(server_errors)


class Skip(Exception):
    pass


def check(cond, msg):
    if not cond:
        raise Fail(msg)


_counter = itertools.count()


class Instance:

    def __init__(self, src_dir, work_dir=None):
        if work_dir is None:
            work_dir = tempfile.mkdtemp(prefix='todo_test_')
            for name in APP_FILES:
                src = os.path.join(src_dir, name)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(work_dir, name))
                elif os.path.exists(src):
                    shutil.copy2(src, work_dir)
        self.dir = work_dir
        self.app_path = os.path.join(work_dir, 'app.py')
        self.mod_name = f'todo_app_under_test_{next(_counter)}'
        self.errors = []

        spec = importlib.util.spec_from_file_location(self.mod_name, self.app_path)
        self.mod = importlib.util.module_from_spec(spec)
        sys.modules[self.mod_name] = self.mod
        spec.loader.exec_module(self.mod)

        import flask
        self.app = getattr(self.mod, 'app', None)
        if not isinstance(self.app, flask.Flask):
            self.app = next((v for v in vars(self.mod).values() if isinstance(v, flask.Flask)), None)
        if self.app is None:
            raise RuntimeError('в app.py не найден объект Flask')
        self.app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False, WTF_CSRF_ENABLED=False)
        self.app.logger.disabled = True
        self._handler = lambda sender, exception, **kw: self.errors.append(exception)
        flask.got_request_exception.connect(self._handler, self.app, weak=False)

        self.db_path = getattr(self.mod, 'DATABASE', None)
        if not self.db_path or not os.path.exists(self.db_path):
            found = glob.glob(os.path.join(work_dir, '*.db'))
            self.db_path = found[0] if found else None

    def close(self, remove_dir=True):
        import flask
        flask.got_request_exception.disconnect(self._handler, self.app)
        sys.modules.pop(self.mod_name, None)
        if remove_dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def url(self, endpoint, **values):
        from flask import url_for
        try:
            with self.app.test_request_context():
                return url_for(endpoint, **values)
        except Exception:
            return ROUTES[endpoint].format(**values)

    def has_endpoint(self, endpoint):
        return endpoint in self.app.view_functions

    def client(self):
        return self.app.test_client()

    def request(self, c, method, path, data=None, allow_500=False):
        before = len(self.errors)
        resp = c.open(path, method=method, data=data)
        if resp.status_code >= 500 and not allow_500:
            raise Fail(f'{method} {path} → {resp.status_code} (сервер упал)', self.errors[before:])
        return resp

    def get(self, c, path, **kw):
        return self.request(c, 'GET', path, **kw)

    def post(self, c, path, data=None, **kw):
        return self.request(c, 'POST', path, data or {}, **kw)

    def session_user(self, c):
        with c.session_transaction() as s:
            return s.get('user_id', s.get('_user_id'))

    def register(self, c, username, password=PASSWORD):
        return self.post(c, self.url('register'), {'username': username, 'password': password})

    def login(self, c, username, password=PASSWORD):
        return self.post(c, self.url('login'), {'username': username, 'password': password})

    def signup(self, name):
        c = self.client()
        self.register(c, name)
        if self.session_user(c) is None:
            self.login(c, name)
        if self.session_user(c) is None:
            raise Fail(f'не удалось зарегистрироваться и войти как "{name}" — остальные проверки теста невозможны')
        return c

    def page(self, c):
        return self.get(c, self.url('home')).get_data(as_text=True)

    def _query(self, sql, args=()):
        if not self.db_path:
            raise Fail('не найден файл базы (*.db)')
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def tasks(self):
        rows = self._query('SELECT * FROM tasks ORDER BY id')
        for r in rows:
            if isinstance(r.get('items'), str):
                try:
                    r['items'] = json.loads(r['items'])
                except ValueError:
                    pass
        return rows

    def task(self, task_id):
        return next((r for r in self.tasks() if r['id'] == task_id), None)

    def users(self):
        return self._query('SELECT * FROM users ORDER BY id')

    def add(self, c, html, marker='checkbox'):
        before = {r['id'] for r in self.tasks()}
        self.post(c, self.url('add_task'), {'task': html, 'marker_type': marker})
        return [r for r in self.tasks() if r['id'] not in before]

    def add_one(self, c, html, marker='checkbox'):
        new = self.add(c, html, marker)
        check(len(new) == 1, f'после добавления задачи ожидалась 1 новая строка в tasks, а их {len(new)}')
        return new[0]

    def completed(self, task_id, item=0):
        row = self.task(task_id)
        return None if row is None else bool(row['items'][item].get('completed'))

    def toggle(self, c, task_id, item=0):
        return self.post(c, self.url('toggle_item', task_id=task_id, item_id=item))

    def delete(self, c, task_id):
        return self.post(c, self.url('delete_task', task_id=task_id))


class PageInfo(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms, self.stylesheets, self.metas = [], [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'form':
            self.forms.append({'method': (a.get('method') or 'get').lower(), 'action': a.get('action') or ''})
        elif tag == 'link' and 'stylesheet' in (a.get('rel') or '').lower():
            self.stylesheets.append(a.get('href') or '')
        elif tag == 'meta':
            self.metas.append(a)


class XssScan(HTMLParser):
    URL_ATTRS = {'href', 'src', 'action', 'formaction', 'xlink:href', 'data'}

    def __init__(self, marker):
        super().__init__()
        self.marker, self.hits, self._in_script = marker, [], 0

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self._in_script += 1
        for k, v in attrs:
            v = v or ''
            if self.marker not in v:
                continue
            if k.startswith('on') or k == 'srcdoc' or (
                    k in self.URL_ATTRS and v.strip().lower().startswith('javascript:')):
                self.hits.append(f'<{tag} {k}="{v}">')

    def handle_endtag(self, tag):
        if tag == 'script' and self._in_script:
            self._in_script -= 1

    def handle_data(self, data):
        if self._in_script and self.marker in data:
            self.hits.append(f'<script>{data.strip()}</script>')


VOID_TAGS = {'br', 'img', 'hr', 'input', 'meta', 'link', 'area', 'base', 'col', 'embed', 'source', 'track', 'wbr'}


class TagBalance(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.stack, self.problems = [], []
        self.feed(html)
        self.close()
        self.problems += [f'не закрыт <{t}>' for t in self.stack]

    def handle_starttag(self, tag, attrs):
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.problems.append(f'лишний </{tag}>')


def item_texts(row):
    return [i.get('text', '') for i in row['items']]


TESTS = []


def test(category, severity, title, why=''):
    def deco(fn):
        TESTS.append({'id': fn.__name__, 'category': category, 'severity': severity,
                      'title': title, 'why': why, 'fn': fn})
        return fn
    return deco


@test('smoke', 'critical', 'Есть все нужные маршруты')
def smoke_routes(t):
    missing = [e for e in ('home', 'register', 'login', 'add_task', 'delete_task', 'toggle_item')
               if not t.has_endpoint(e)]
    check(not missing, f'нет эндпоинтов: {", ".join(missing)}')


@test('smoke', 'major', 'Страницы регистрации и входа открываются')
def smoke_auth_pages(t):
    c = t.client()
    for ep in ('register', 'login'):
        r = t.get(c, t.url(ep))
        check(r.status_code == 200, f'GET {t.url(ep)} → {r.status_code}')


@test('smoke', 'minor', 'Все CSS-файлы из шаблонов существуют')
def smoke_css(t):
    anon = t.client()
    pages = {t.url('register'): anon, t.url('login'): anon}
    pages[t.url('home')] = t.signup('alice')
    broken = []
    for path, c in pages.items():
        for href in PageInfo(t.get(c, path).get_data(as_text=True)).stylesheets:
            if href.startswith('/') and t.get(c, href).status_code != 200:
                broken.append(f'{path} → {href}')
    check(not broken, 'стили не найдены (404): ' + '; '.join(broken))


@test('smoke', 'minor', 'На страницах есть <meta name="viewport">', 'без него на телефоне страница мелкая')
def smoke_viewport(t):
    anon = t.client()
    pages = {t.url('register'): anon, t.url('login'): anon, t.url('home'): t.signup('alice')}
    missing = [p for p, c in pages.items()
               if not any(m.get('name') == 'viewport' for m in PageInfo(t.get(c, p).get_data(as_text=True)).metas)]
    check(not missing, 'нет viewport на: ' + ', '.join(missing))


@test('auth', 'critical', 'Форма на странице входа действительно логинит',
      'проверяется именно HTML-форма: её action и поля')
def auth_login_form(t):
    t.register(t.client(), 'alice')
    c = t.client()
    page = t.get(c, t.url('login')).get_data(as_text=True)
    forms = [f for f in PageInfo(page).forms if f['method'] == 'post']
    check(forms, 'на странице входа нет формы method="post"')
    action = forms[0]['action'] or t.url('login')
    t.post(c, action, {'username': 'alice', 'password': PASSWORD})
    check(t.session_user(c) is not None,
          f'после отправки формы входа (action="{action}") пользователь не залогинен')


@test('auth', 'major', 'Форма на странице регистрации создаёт пользователя')
def auth_register_form(t):
    c = t.client()
    page = t.get(c, t.url('register')).get_data(as_text=True)
    forms = [f for f in PageInfo(page).forms if f['method'] == 'post']
    check(forms, 'на странице регистрации нет формы method="post"')
    action = forms[0]['action'] or t.url('register')
    t.post(c, action, {'username': 'alice', 'password': PASSWORD})
    check(any(u['username'] == 'alice' for u in t.users()), f'форма (action="{action}") не создала пользователя')


@test('auth', 'critical', 'Неверный пароль не пускает')
def auth_wrong_password(t):
    t.register(t.client(), 'alice')
    c = t.client()
    t.login(c, 'alice', 'wrong-password')
    check(t.session_user(c) is None, 'вошли с неверным паролем')


@test('auth', 'major', 'Вход без поля password не роняет сервер')
def auth_missing_password(t):
    t.register(t.client(), 'alice')
    c = t.client()
    t.post(c, t.url('login'), {'username': 'alice'})
    check(t.session_user(c) is None, 'вошли без пароля')


@test('auth', 'major', 'Повторная регистрация того же имени отклоняется')
def auth_duplicate(t):
    t.register(t.client(), 'alice')
    t.register(t.client(), 'alice', 'other-pass')
    n = sum(u['username'] == 'alice' for u in t.users())
    check(n == 1, f'пользователей "alice": {n}')


@test('auth', 'minor', 'Пустое или пробельное имя/пароль не регистрируются')
def auth_empty(t):
    for u, p in (('', ''), ('alice', ''), ('', PASSWORD), ('   ', PASSWORD)):
        t.register(t.client(), u, p)
    created = [repr(u['username']) for u in t.users()]
    check(not created, 'созданы пользователи: ' + ', '.join(created))


@test('auth', 'minor', 'Имя обрезается от пробелов ("alice" и " alice " — один пользователь)')
def auth_trim(t):
    t.register(t.client(), 'alice')
    t.register(t.client(), ' alice ')
    names = [u['username'] for u in t.users()]
    check(len(names) == 1, f'создано {len(names)} пользователя: {names}')


@test('auth', 'major', 'Есть выход из аккаунта')
def auth_logout(t):
    check(t.has_endpoint('logout'), 'маршрута logout нет')
    c = t.signup('alice')
    r = t.post(c, t.url('logout'))
    if r.status_code == 405:
        t.get(c, t.url('logout'))
    check(t.session_user(c) is None, 'после logout пользователь всё ещё в сессии')


@test('auth', 'major', 'secret_key не меняется после перезапуска', 'иначе все вылетают из аккаунта при рестарте')
def auth_secret_key_stable(t):
    second = Instance(None, work_dir=t.dir)
    try:
        check(t.app.secret_key == second.app.secret_key,
              'при повторном запуске app.py получился другой secret_key (os.urandom при старте?)')
    finally:
        second.close(remove_dir=False)


@test('access', 'critical', 'Главная без входа не открывается (редирект)')
def access_anon_home(t):
    r = t.get(t.client(), t.url('home'))
    check(r.status_code in REDIRECTS, f'аноним получил {r.status_code} вместо редиректа')


@test('access', 'minor', 'Аноним с главной попадает на регистрацию')
def access_anon_to_register(t):
    r = t.get(t.client(), t.url('home'))
    loc = r.headers.get('Location', '')
    check(r.status_code in REDIRECTS and t.url('register') in loc,
          f'статус {r.status_code}, Location="{loc}"')


@test('access', 'critical', 'Аноним не может добавить задачу (и сервер не падает)')
def access_anon_add(t):
    new = t.add(t.client(), 'anon task')
    check(not new, 'аноним создал задачу')


@test('access', 'critical', 'Аноним не может удалить чужую задачу')
def access_anon_delete(t):
    row = t.add_one(t.signup('alice'), 'alice task')
    t.delete(t.client(), row['id'])
    check(t.task(row['id']) is not None, f'аноним удалил задачу {row["id"]}')


@test('access', 'critical', 'Аноним не может отметить чужую задачу')
def access_anon_toggle(t):
    row = t.add_one(t.signup('alice'), 'alice task')
    t.toggle(t.client(), row['id'])
    check(t.completed(row['id']) is False, 'аноним изменил отметку')


@test('access', 'critical', 'Пользователь не видит чужие задачи')
def access_isolation_list(t):
    t.add_one(t.signup('alice'), 'ALICE_SECRET_7f3a')
    check('ALICE_SECRET_7f3a' not in t.page(t.signup('bob')), 'bob видит задачу alice')


@test('access', 'critical', 'Пользователь не может удалить чужую задачу по ссылке')
def access_isolation_delete(t):
    row = t.add_one(t.signup('alice'), 'alice task')
    t.delete(t.signup('bob'), row['id'])
    check(t.task(row['id']) is not None, f'bob удалил задачу alice через /delete/{row["id"]}')


@test('access', 'critical', 'Пользователь не может отметить чужую задачу по ссылке')
def access_isolation_toggle(t):
    row = t.add_one(t.signup('alice'), 'alice task')
    t.toggle(t.signup('bob'), row['id'])
    check(t.completed(row['id']) is False, 'bob изменил отметку в задаче alice')


@test('access', 'critical', 'Контроль: свои задачи создаются, видны, отмечаются и удаляются',
      'проверяет, что защита не сломала нормальную работу')
def access_owner_crud(t):
    c = t.signup('alice')
    row = t.add_one(c, 'OWN_TASK_91c2')
    check('OWN_TASK_91c2' in t.page(c), 'своя задача не видна на главной')
    t.toggle(c, row['id'])
    check(t.completed(row['id']) is True, 'своя задача не отмечается')
    t.toggle(c, row['id'])
    check(t.completed(row['id']) is False, 'с задачи не снимается отметка')
    t.delete(c, row['id'])
    check(t.task(row['id']) is None, 'своя задача не удаляется')


@test('access', 'major', 'Задача сохраняется с user_id того, кто её создал')
def access_owner_saved(t):
    c = t.signup('alice')
    row = t.add_one(c, 'alice task')
    if 'user_id' not in row:
        raise Skip('в таблице tasks нет колонки user_id')
    check(row['user_id'] == t.session_user(c), f'user_id={row["user_id"]}, а вошёл {t.session_user(c)}')


XSS_PAYLOADS = {
    'script_tag': "<script>alert('{m}')</script>",
    'img_onerror': "<img src=x onerror=\"alert('{m}')\">",
    'svg_onload': "<svg onload=\"alert('{m}')\"></svg>",
    'javascript_link': "<a href=\"javascript:alert('{m}')\">click</a>",
    'allowed_tag_evil_attr': "<b onmouseover=\"alert('{m}')\">hover</b>",
    'iframe_srcdoc': "<iframe srcdoc=\"<script>alert('{m}')</script>\"></iframe>",
    'after_line_break': "safe line<br>text <img src=x onerror=\"alert('{m}')\">",
    'font_evil_attr': "<font face=\"Arial\" onclick=\"alert('{m}')\">text</font>",
}


def _make_xss_test(name, payload):
    marker = f'XSS_{name.upper()}'

    def fn(t):
        c = t.signup('alice')
        t.add(c, payload.format(m=marker))
        scan = XssScan(marker)
        scan.feed(t.page(c))
        check(not scan.hits, 'на странице исполняемый код: ' + ' | '.join(scan.hits))

    fn.__name__ = f'xss_{name}'
    test('xss', 'critical', f'XSS не проходит: {name}')(fn)


for _n, _p in XSS_PAYLOADS.items():
    _make_xss_test(_n, _p)


@test('xss', 'major', 'Контроль: форматирование (жирный/курсив/подчёркнутый/шрифт) сохраняется',
      'чтобы чистка HTML не вырезала всё подряд')
def xss_formatting_kept(t):
    c = t.signup('alice')
    t.add(c, '<b>BOLD_MK</b> <i>ITAL_MK</i> <u>UNDER_MK</u> <font face="Georgia">FONT_MK</font>')
    html = t.page(c)
    lost = [tag for tag, mk in (('b', 'BOLD_MK'), ('i', 'ITAL_MK'), ('u', 'UNDER_MK'), ('font', 'FONT_MK'))
            if not re.search(rf'<{tag}\b[^>]*>\s*{mk}', html)]
    check(not lost, 'потеряны теги: ' + ', '.join(f'<{t_}>' for t_ in lost))


def _split_test(name, html, expected, title, severity='major', why=''):
    def fn(t):
        row = t.add_one(t.signup('alice'), html)
        got = item_texts(row)
        check(got == expected, f'ввод {html!r} → пункты {got}, ожидалось {expected}')

    fn.__name__ = f'parsing_{name}'
    test('parsing', severity, title, why)(fn)


_split_test('br', 'one<br>two<br>three', ['one', 'two', 'three'], 'Строки через <br> → отдельные пункты')
_split_test('div', '<div>one</div><div>two</div><div>three</div>', ['one', 'two', 'three'],
            'Строки через <div> → отдельные пункты', why='так Enter работает в Chrome/Edge/Firefox')
_split_test('mixed', 'one<div>two</div><div>three</div>', ['one', 'two', 'three'],
            'Первая строка без <div>, остальные в <div> (тоже типично для Chrome)')
_split_test('empty_lines', 'a<br><br><br>b', ['a', 'b'], 'Пустые строки не становятся пунктами', 'minor')
_split_test('unicode', 'Привет 🌍<br>Ёлка &amp; ёж', ['Привет 🌍', 'Ёлка & ёж'],
            'Контроль: кириллица, эмодзи и &amp; не портятся', 'minor')


@test('parsing', 'major', 'После разбивки у каждого пункта закрыты все теги',
      'иначе форматирование «протекает» на соседние задачи')
def parsing_tags_balanced(t):
    c = t.signup('alice')
    bad = []
    for html in ('<b>bold<br>still bold</b>', '<i>a<br>b<br>c</i>', '<font face="Arial">x<br>y</font>'):
        for row in t.add(c, html):
            for item in row['items']:
                problems = TagBalance(item.get('html', '')).problems
                if problems:
                    bad.append(f'{item.get("html")!r}: {", ".join(problems)}')
    check(not bad, '; '.join(bad))


@test('parsing', 'major', 'Пустой ввод не создаёт задачу', 'JS-проверку легко обойти, решает сервер')
def parsing_empty_input(t):
    c = t.signup('alice')
    created = [html for html in ('', '   ', '<br>', '<br><br>', '<div><br></div>', '&nbsp;', '<p></p>', '<b> </b>')
               if t.add(c, html)]
    check(not created, 'созданы задачи из: ' + ', '.join(repr(h) for h in created))


@test('validation', 'minor', 'Неизвестный marker_type не сохраняется как есть')
def validation_marker(t):
    new = t.add(t.signup('alice'), 'task', marker='evil<script>')
    bad = [r['marker_type'] for r in new if r.get('marker_type') not in ('checkbox', 'bullet', 'numbered')]
    check(not bad, f'сохранён marker_type={bad}')


@test('validation', 'major', 'Отметка несуществующего пункта не роняет сервер и ничего не меняет')
def validation_toggle_range(t):
    c = t.signup('alice')
    row = t.add_one(c, 'only one')
    t.toggle(c, row['id'], 999)
    check(t.task(row['id'])['items'] == row['items'], 'пункты изменились')


@test('validation', 'minor', 'Удаление/отметка несуществующей задачи не роняют сервер')
def validation_missing_task(t):
    c = t.signup('alice')
    t.delete(c, 999999)
    t.toggle(c, 999999)


@test('validation', 'minor', 'Большой ввод (200 КБ) не роняет сервер')
def validation_big_input(t):
    t.add(t.signup('alice'), '<br>'.join(['строка ' * 20] * 1300))


class Colors:
    def __init__(self, on):
        c = (lambda code: f'\033[{code}m') if on else (lambda code: '')
        self.green, self.red, self.yellow, self.magenta = c('32'), c('31'), c('33'), c('35')
        self.dim, self.bold, self.reset = c('2'), c('1'), c('0')


def describe_server_errors(exceptions, app_path, verbose):
    lines = []
    for exc in exceptions:
        if verbose:
            lines += ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip().splitlines()
            continue
        frames = [f for f in traceback.extract_tb(exc.__traceback__)
                  if os.path.normcase(os.path.abspath(f.filename)) == os.path.normcase(app_path)]
        for f in frames[-2:]:
            lines.append(f'app.py:{f.lineno} в {f.name}(): {f.line}')
        lines.append(f'{type(exc).__name__}: {exc}')
    return lines


def run_test(spec, src_dir, verbose):
    result = {k: spec[k] for k in ('id', 'category', 'severity', 'title', 'why')}
    inst = None
    old_cwd = os.getcwd()
    try:
        inst = Instance(src_dir)
        os.chdir(inst.dir)
        spec['fn'](inst)
        result['status'] = 'PASS'
    except Fail as e:
        result.update(status='FAIL', message=str(e),
                      details=describe_server_errors(e.server_errors, inst.app_path, verbose) if inst else [])
    except Skip as e:
        result.update(status='SKIP', message=str(e))
    except Exception as e:
        where = 'app.py не загрузился' if inst is None else 'ошибка внутри теста'
        tb = traceback.format_exception(type(e), e, e.__traceback__)
        result.update(status='ERROR', message=f'{where}: {type(e).__name__}: {e}',
                      details=''.join(tb if verbose else tb[-3:]).rstrip().splitlines())
    finally:
        os.chdir(old_cwd)
        if inst is not None:
            inst.close()
    return result


def setup_flask(app_dir, site_packages):
    candidates = list(site_packages or [])
    for venv in ('venv', '.venv', 'env'):
        candidates += glob.glob(os.path.join(app_dir, venv, 'Lib', 'site-packages'))
        candidates += glob.glob(os.path.join(app_dir, venv, 'lib', 'python*', 'site-packages'))
    try:
        import flask
        sys.path += [p for p in candidates if p not in sys.path]
        return None
    except ImportError:
        pass
    for path in candidates:
        sys.path.insert(0, path)
        try:
            import flask
            return path
        except ImportError:
            sys.path.remove(path)
    raise SystemExit('Flask не найден. Установи: pip install flask  или укажи --site-packages <путь>')


def fast_password_hashing():
    try:
        import werkzeug.security as ws
    except ImportError:
        return
    original = ws.generate_password_hash

    def fast(password, method='pbkdf2:sha256:1', salt_length=16):
        return original(password, method=method, salt_length=salt_length)

    ws.generate_password_hash = fast


def here():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def own_console():
    if os.name != 'nt':
        return False
    try:
        import ctypes
        n = ctypes.windll.kernel32.GetConsoleProcessList((ctypes.c_uint * 8)(), 8)
        return n <= (2 if getattr(sys, 'frozen', False) else 1)
    except Exception:
        return False


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    ap = argparse.ArgumentParser(description='Тесты для To-do list manager')
    ap.add_argument('app_dir', nargs='?', help='папка с app.py (по умолчанию та, где лежит сам тест)')
    ap.add_argument('-k', dest='keyword', help='только тесты, где id или название содержат эту строку')
    ap.add_argument('-c', '--category', nargs='+', choices=CATEGORIES, help='только эти категории')
    ap.add_argument('-s', '--severity', choices=list(SEVERITY_ORDER), help='только эта важность и выше')
    ap.add_argument('-v', '--verbose', action='store_true', help='полные трейсбеки')
    ap.add_argument('-x', '--fail-fast', action='store_true', help='остановиться на первом FAIL/ERROR')
    ap.add_argument('-q', '--quiet', action='store_true', help='не печатать PASS')
    ap.add_argument('--json', metavar='FILE', help='сохранить отчёт в JSON')
    ap.add_argument('--site-packages', nargs='+', help='где искать Flask, если его нет в этом Python')
    ap.add_argument('--no-color', action='store_true')
    ap.add_argument('--list', action='store_true', help='показать тесты и выйти')
    args = ap.parse_args()

    selected = [t for t in TESTS
                if (not args.category or t['category'] in args.category)
                and (not args.keyword or args.keyword.lower() in (t['id'] + ' ' + t['title']).lower())
                and (not args.severity or SEVERITY_ORDER[t['severity']] <= SEVERITY_ORDER[args.severity])]

    if args.list:
        for t in selected:
            print(f'{t["category"]:<11}{t["severity"]:<9}{t["id"]:<32}{t["title"]}')
        return 0

    app_dir = os.path.abspath(args.app_dir or here())
    if not os.path.isfile(os.path.join(app_dir, 'app.py')):
        print(f'В "{app_dir}" нет app.py. Положи тест в папку проекта или передай путь к ней.')
        return 2
    used_sp = setup_flask(app_dir, args.site_packages)
    fast_password_hashing()

    if os.name == 'nt':
        os.system('')
    col = Colors(not args.no_color and sys.stdout.isatty())
    try:
        from importlib.metadata import version
        flask_version = version('flask')
    except Exception:
        flask_version = '?'
    print(f'{col.bold}To-do tests{col.reset}  {app_dir}')
    print(f'{col.dim}Python {sys.version.split()[0]}, Flask {flask_version}'
          + (f', библиотеки из {used_sp}' if used_sp else '') + f', тестов: {len(selected)}{col.reset}')

    tag = {'PASS': col.green + 'PASS ', 'FAIL': col.red + 'FAIL ',
           'SKIP': col.yellow + 'SKIP ', 'ERROR': col.magenta + 'ERROR'}
    results, current_cat = [], None
    for spec in selected:
        r = run_test(spec, app_dir, args.verbose)
        results.append(r)
        if r['status'] == 'PASS' and args.quiet:
            continue
        if spec['category'] != current_cat:
            current_cat = spec['category']
            print(f'\n{col.bold}[{current_cat}]{col.reset}')
        sev = f' [{r["severity"].upper()}]' if r['status'] in ('FAIL', 'ERROR') else ''
        print(f'  {tag[r["status"]]}{col.reset}{sev} {r["title"]}  {col.dim}({r["id"]}){col.reset}')
        if r.get('message'):
            print(f'        {r["message"]}')
        if r['status'] == 'FAIL' and r.get('why'):
            print(f'        {col.dim}зачем: {r["why"]}{col.reset}')
        for line in r.get('details', []):
            print(f'        {col.dim}{line}{col.reset}')
        if args.fail_fast and r['status'] in ('FAIL', 'ERROR'):
            break

    count = {s: sum(r['status'] == s for r in results) for s in ('PASS', 'FAIL', 'ERROR', 'SKIP')}
    by_sev = {s: sum(r['status'] == 'FAIL' and r['severity'] == s for r in results) for s in SEVERITY_ORDER}
    print(f'\n{col.bold}Итог:{col.reset} {col.green}{count["PASS"]} прошло{col.reset}, '
          f'{col.red}{count["FAIL"]} багов{col.reset} '
          f'(critical {by_sev["critical"]}, major {by_sev["major"]}, minor {by_sev["minor"]}), '
          f'{count["ERROR"]} ошибок, {count["SKIP"]} пропущено')

    if args.json:
        with open(args.json, 'w', encoding='utf-8') as f:
            json.dump({'app_dir': app_dir, 'summary': count, 'failed_by_severity': by_sev, 'results': results},
                      f, ensure_ascii=False, indent=2)
        print(f'Отчёт: {os.path.abspath(args.json)}')
    return 1 if count['FAIL'] or count['ERROR'] else 0


if __name__ == '__main__':
    try:
        code = main()
    except SystemExit as e:
        code = e.code
        if isinstance(code, str):
            print(code)
            code = 2
    if own_console():
        try:
            input('\nEnter - закрыть')
        except (EOFError, KeyboardInterrupt):
            pass
    sys.exit(code)
