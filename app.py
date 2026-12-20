from flask import Flask, render_template, request, redirect, session, url_for, g
from html.parser import HTMLParser
import re
import sqlite3
import json
import os
import requests
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import date

app = Flask(__name__)
app.secret_key = os.urandom(24)  # Use a random secret key for session management

DATABASE = os.path.join(os.path.dirname(__file__), "tasks.db")

class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []

    def handle_data(self, data):
        self.text.append(data)

    def get_text(self):
        return ''.join(self.text)


def extract_text_from_html(html):
    parser = TextExtractor()
    parser.feed(html)
    return parser.get_text()


def split_html_by_lines(html_content):
    """Split HTML content by line breaks, preserving formatting within each line."""
    html_content = re.sub(r'<br\s*/?>', '###LINE_BREAK###', html_content, flags=re.IGNORECASE)
    segments = html_content.split('###LINE_BREAK###')
    items = []

    for segment in segments:
        segment = segment.strip()
        if segment:
            text = extract_text_from_html(segment)
            if text.strip():
                items.append({"text": text.strip(), "html": segment, "completed": False})

    return items


def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


def close_db(e=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "username TEXT NOT NULL UNIQUE, "
        "password_hash TEXT NOT NULL"
        ")"
    )
    db.execute(
    "CREATE TABLE IF NOT EXISTS tasks ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "marker_type TEXT NOT NULL, "
    "items TEXT NOT NULL, "
    "category TEXT NOT NULL DEFAULT 'general', "
    "user_id INTEGER NOT NULL "
    ")"
    )
    db.commit()

def load_tasks(category=None, page=1, per_page=5):
    db = get_db()
    if category:
        offset = (page - 1) * per_page
        cursor = db.execute(
            'SELECT id, marker_type, items, category FROM tasks WHERE user_id = ? AND category = ? ORDER BY id DESC LIMIT ? OFFSET ?',
            (session.get('user_id'), category, per_page, offset)
        )
    else:
        offset = (page - 1) * per_page
        cursor = db.execute(
            'SELECT id, marker_type, items, category FROM tasks WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?',
            (session.get('user_id'), per_page, offset)
        )
    rows = cursor.fetchall()
    tasks = []
    for row in rows:
        tasks.append({
            'id': row['id'],
            'marker_type': row['marker_type'],
            'items': json.loads(row['items']),
            'category': row['category'],
        })
    return tasks

def get_weather(date):
    url = 'https://api.open-meteo.com/v1/forecast'
    params = {
        "latitude": 56.95295,
        "longitude": 24.106,
        "daily": "temperature_2m_max,precipitation_sum,relative_humidity_2m_max,windspeed_10m_max,winddirection_10m_dominant",
        "timezone": "Europe/Riga"
    }
    WIND_DIRECTIONS = ['North', 'North-east', 'East', 'South-east', 'South', 'South-west', 'West', 'North-west']
    response = requests.get(url, params=params, timeout = 5)
    data = response.json()
    if 'daily' not in data:
        return {'temp': None, 'precip': None, 'humid': None, 'wind_speed': None, 'wind_direction': None, 'message': 'We do not know the weather, but for us it is always sunny', 'bg': 'sun.jpg'}
    index = data['daily']['time'].index(date)
    temp = data['daily']['temperature_2m_max'][index]
    precip = data['daily']['precipitation_sum'][index]
    humid = data['daily'].get('relative_humidity_2m_max', [None])[index]
    windspeed = data['daily'].get('windspeed_10m_max', [None])[index]
    winddirection = data['daily'].get('winddirection_10m_dominant', [None])[index]
    wind_dir = WIND_DIRECTIONS[round(winddirection / 45) % 8] if winddirection is not None else None
    if precip > 0 and temp < 0:
        bg = 'snow.gif'
    elif humid is not None and humid > 75 and temp > 0:
        bg = 'clouds.gif'
    elif precip > 0:
        bg = 'rain.gif'
    else:
        bg = 'sun.jpg'
    return {
        'temp': temp,
        'precip': precip,
        'humid': humid,
        'wind_speed': windspeed,
        'wind_direction': wind_dir,
        'bg': bg
}

def add_task_to_db(marker_type, items, user_id, category='general'):
    db = get_db()
    db.execute(
        'INSERT INTO tasks (marker_type, items, category, user_id) VALUES (?, ?, ?, ?)',
        (marker_type, json.dumps(items, ensure_ascii=False), category, user_id)
    )
    db.commit()


def delete_task_from_db(task_id):
    db = get_db()
    db.execute('DELETE FROM tasks WHERE id = ? AND user_id = ?', (task_id, session.get('user_id')))
    db.commit()


def toggle_item_in_db(task_id, item_id):
    db = get_db()
    cursor = db.execute('SELECT items FROM tasks WHERE id = ? AND user_id = ?', (task_id, session.get('user_id')))
    row = cursor.fetchone()
    if row is None:
        return
    items = json.loads(row['items'])
    if 0 <= item_id < len(items):
        items[item_id]['completed'] = not items[item_id].get('completed', False)
        db.execute('UPDATE tasks SET items = ? WHERE id = ? AND user_id = ?', (json.dumps(items, ensure_ascii=False), task_id, session.get('user_id')))
        db.commit()

with app.app_context():
    init_db()

@app.teardown_appcontext
def teardown_db(exception):
    close_db(exception)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        if username and password and confirm_password:
            if password != confirm_password:
                return render_template('register.html', error="Passwords do not match.")
            password_hash = generate_password_hash(password)
            db = get_db()
            try:
                db.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)", (username, password_hash))
                db.commit()
            except sqlite3.IntegrityError:
                return render_template('register.html', error="Username already exists.")
            else:
                return redirect(url_for('login'))
        else:
            return render_template('register.html', error="Please provide both username and password.")
    return render_template('register.html')

        

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        db = get_db()
        user = db.execute("SELECT id, username, password_hash FROM users WHERE username = ?", (username,)).fetchone()
        if user and check_password_hash(user['password_hash'], password):
            session['user_id'] = user['id']
            return redirect(url_for('home'))
        else:
            return render_template('login.html', error='Invalid username or password.')
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    return redirect(url_for('login'))

@app.route('/')
def home():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    category = request.args.get('category')
    page = request.args.get('page', 1, type=int)
    per_page = 5
    db = get_db()
    if category:
        total = db.execute('SELECT COUNT(*) FROM tasks WHERE user_id = ? AND category = ?', (session.get('user_id'), category)).fetchone()[0]
    else:
        total = db.execute('SELECT COUNT(*) FROM tasks WHERE user_id = ?', (session.get('user_id'),)).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    tasks = load_tasks(category, page, per_page)
    today = date.today().isoformat()
    weather = get_weather(today)
    rows = db.execute('SELECT DISTINCT category FROM tasks WHERE user_id = ?', (session.get('user_id'),)).fetchall()
    categories = [row['category'] for row in rows]
    return render_template('index.html', tasks=tasks, weather=weather,
                           current_category=category, categories=categories,
                           page=page, total_pages=total_pages)


@app.route('/add', methods=['POST'])
def add_task():
    task_html = request.form.get('task', '').strip()
    marker_type = request.form.get('marker_type', 'checkbox')
    user_id = session.get('user_id')
    category = request.form.get('category', 'general').strip() or 'general'
    if 'user_id' not in session: 
        return redirect(url_for('login'))
    if task_html:
        items = split_html_by_lines(task_html)
        if not items:
            text = extract_text_from_html(task_html)
            items = [{'text': text, 'html': task_html, 'completed': False}]
        add_task_to_db(marker_type, items, user_id, category)
    return redirect(url_for('home'))


@app.route('/delete/<int:task_id>', methods=['POST'])
def delete_task(task_id):
    if 'user_id' not in session: 
        return redirect(url_for('login'))
    delete_task_from_db(task_id)
    return redirect(url_for('home'))

@app.route('/toggle/<int:task_id>/<int:item_id>', methods=['POST'])
def toggle_item(task_id, item_id):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    toggle_item_in_db(task_id, item_id)
    return redirect(url_for('home'))


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
