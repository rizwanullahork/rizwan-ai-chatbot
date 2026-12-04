import json
import os
import re
import secrets
import ssl
import tempfile
import threading
from contextlib import contextmanager
from functools import wraps
from urllib.parse import parse_qs, unquote, urlparse

import requests
from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

try:
    import pg8000.dbapi as pg_dbapi
except ImportError:
    pg_dbapi = None

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path=None):
    if path is None:
        path = os.path.join(BASE_DIR, ".env")

    if not os.path.exists(path):
        return

    with open(path, "r", encoding="utf-8") as file:
        for line in file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")

            if key and key not in os.environ:
                os.environ[key] = value


load_dotenv()

_WEAK_SECRETS = {"", "change-this-secret-key", "change-this-to-a-random-secret"}
_configured_secret = os.environ.get("FLASK_SECRET_KEY", "").strip()
if _configured_secret in _WEAK_SECRETS:
    app.secret_key = secrets.token_hex(32)
    app.logger.warning(
        "FLASK_SECRET_KEY is missing or using a placeholder; generated a temporary runtime key."
    )
else:
    app.secret_key = _configured_secret

API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "openrouter/free"
DEFAULT_MAX_TOKENS = 800
MAX_MESSAGE_LENGTH = 4000
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
MIN_PASSWORD_LENGTH = 6
PASSWORD_HASH_METHOD = "pbkdf2:sha256"

CHAT_MEMORY = {}
MAX_MEMORY_MESSAGES = 20
DATA_LOCK = threading.Lock()
_DB_SCHEMA_READY = False


def resolve_data_dir():
    """Return a writable directory for JSON storage when no database is configured."""
    configured = os.environ.get("DATA_DIR", "").strip()
    if configured:
        return configured

    if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return os.path.join(tempfile.gettempdir(), "rizwan-ai-chatbot")

    try:
        fd, probe_path = tempfile.mkstemp(prefix=".probe_", dir=BASE_DIR)
        os.close(fd)
        os.remove(probe_path)
        return BASE_DIR
    except OSError:
        return os.path.join(tempfile.gettempdir(), "rizwan-ai-chatbot")


DATA_DIR = resolve_data_dir()
USERS_FILE = os.path.join(DATA_DIR, "users.json")
CHAT_HISTORY_FILE = os.path.join(DATA_DIR, "chat_history.json")

if DATA_DIR != BASE_DIR:
    app.logger.warning(
        "Project directory is read-only or serverless; using temporary DATA_DIR=%s unless DATABASE_URL is set.",
        DATA_DIR,
    )


def get_database_url():
    """Return the first configured PostgreSQL connection URL, if any."""
    for key in (
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_PRISMA_URL",
        "DATABASE_URL_UNPOOLED",
        "POSTGRES_URL_NON_POOLING",
    ):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return ""


def _connect_db():
    """Open a PostgreSQL connection using pg8000 from DATABASE_URL/POSTGRES_URL."""
    if pg_dbapi is None:
        raise RuntimeError("pg8000 must be installed when DATABASE_URL or POSTGRES_URL is set.")

    db_url = get_database_url()
    parsed = urlparse(db_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    user = unquote(parsed.username or "")
    password = unquote(parsed.password) if parsed.password is not None else None
    database = unquote(parsed.path.lstrip("/")) or None

    query = parse_qs(parsed.query)
    sslmode = (query.get("sslmode", [""])[0] or "").lower()
    if sslmode == "disable":
        ssl_context = None
    elif sslmode in {"require", "verify-ca", "verify-full", "prefer", "allow"} or host not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        ssl_context = ssl.create_default_context()
    else:
        ssl_context = None

    return pg_dbapi.connect(
        user=user,
        host=host,
        database=database,
        port=port,
        password=password,
        ssl_context=ssl_context,
        timeout=10,
    )


def _ensure_db_schema(conn):
    """Create PostgreSQL tables and indexes once per process."""
    global _DB_SCHEMA_READY
    if _DB_SCHEMA_READY:
        return

    with DATA_LOCK:
        if _DB_SCHEMA_READY:
            return
        cur = conn.cursor()
        try:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id BIGSERIAL PRIMARY KEY,
                    username TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_chat_messages_username_id
                ON chat_messages (username, id)
                """
            )
            conn.commit()
            _DB_SCHEMA_READY = True
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()


@contextmanager
def db_cursor():
    """Yield a committed/rolled-back PostgreSQL cursor for the configured database."""
    conn = _connect_db()
    try:
        _ensure_db_schema(conn)
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
    finally:
        conn.close()


def get_api_key():
    return os.environ.get("OPENROUTER_API_KEY", "").strip()


def get_model():
    return os.environ.get("OPENROUTER_MODEL", "").strip() or DEFAULT_MODEL


def get_max_tokens():
    raw = os.environ.get("OPENROUTER_MAX_TOKENS", "").strip()
    if not raw:
        return DEFAULT_MAX_TOKENS
    try:
        value = int(raw)
        return value if value > 0 else DEFAULT_MAX_TOKENS
    except ValueError:
        return DEFAULT_MAX_TOKENS


def get_admin_username():
    return os.environ.get("ADMIN_USERNAME", "").strip() or "Rizwan"


def is_admin():
    return session.get("username") == get_admin_username()


def load_json_file(path, default):
    if not os.path.exists(path):
        return default

    with open(path, "r", encoding="utf-8") as file:
        try:
            data = json.load(file)
            return data if isinstance(data, type(default)) else default
        except json.JSONDecodeError:
            return default


def save_json_file(path, data):
    directory = os.path.dirname(path) or DATA_DIR
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def load_chat_history():
    return load_json_file(CHAT_HISTORY_FILE, {})


def save_chat_history(history):
    save_json_file(CHAT_HISTORY_FILE, history)


def get_user_history(username=None):
    username = username or session["username"]
    if get_database_url():
        with db_cursor() as cur:
            cur.execute(
                "SELECT role, content FROM chat_messages WHERE username = %s ORDER BY id ASC",
                (username,),
            )
            return [{"role": row[0], "content": row[1]} for row in cur.fetchall()]

    with DATA_LOCK:
        history = load_chat_history()
        return list(history.get(username, []))


def save_user_exchange(username, user_message, reply):
    if get_database_url():
        with db_cursor() as cur:
            cur.execute(
                "INSERT INTO chat_messages (username, role, content) VALUES (%s, %s, %s)",
                (username, "user", user_message),
            )
            cur.execute(
                "INSERT INTO chat_messages (username, role, content) VALUES (%s, %s, %s)",
                (username, "assistant", reply),
            )
        return

    with DATA_LOCK:
        history = load_chat_history()
        user_messages = history.setdefault(username, [])
        user_messages.append({"role": "user", "content": user_message})
        user_messages.append({"role": "assistant", "content": reply})
        save_chat_history(history)

        memory = CHAT_MEMORY.setdefault(username, [])
        memory.append({"role": "user", "content": user_message})
        memory.append({"role": "assistant", "content": reply})
        if len(memory) > MAX_MEMORY_MESSAGES:
            del memory[:-MAX_MEMORY_MESSAGES]


def get_user_memory():
    username = session["username"]
    if get_database_url():
        with db_cursor() as cur:
            cur.execute(
                "SELECT role, content FROM chat_messages WHERE username = %s ORDER BY id DESC LIMIT %s",
                (username, MAX_MEMORY_MESSAGES),
            )
            rows = cur.fetchall()
        return [{"role": row[0], "content": row[1]} for row in reversed(rows)]

    with DATA_LOCK:
        if username not in CHAT_MEMORY:
            history = load_chat_history()
            CHAT_MEMORY[username] = list(history.get(username, [])[-MAX_MEMORY_MESSAGES:])
        return list(CHAT_MEMORY[username])


def clear_user_history(username=None):
    """Delete chat history for one user, or all users when username is None."""
    if get_database_url():
        with db_cursor() as cur:
            if username:
                cur.execute("DELETE FROM chat_messages WHERE username = %s", (username,))
            else:
                cur.execute("DELETE FROM chat_messages")
        return

    with DATA_LOCK:
        history = load_chat_history()
        if username:
            CHAT_MEMORY.pop(username, None)
            history.pop(username, None)
        else:
            CHAT_MEMORY.clear()
            history = {}
        save_chat_history(history)


def load_users():
    return load_json_file(USERS_FILE, {})


def save_users(users):
    save_json_file(USERS_FILE, users)


def register_user(username, password):
    """Create a user if username is available (case-insensitive); return False if taken."""
    password_hash = generate_password_hash(password, method=PASSWORD_HASH_METHOD)
    if get_database_url():
        try:
            with db_cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                    (username,),
                )
                if cur.fetchone() is not None:
                    return False
                cur.execute(
                    "INSERT INTO users (username, password_hash) VALUES (%s, %s)",
                    (username, password_hash),
                )
            return True
        except pg_dbapi.IntegrityError:
            return False

    with DATA_LOCK:
        users = load_users()
        if any(existing.lower() == username.lower() for existing in users):
            return False

        users[username] = password_hash
        save_users(users)
        return True


def verify_user_credentials(username, password):
    """Return True if username exists and password matches its stored hash."""
    if get_database_url():
        with db_cursor() as cur:
            cur.execute("SELECT password_hash FROM users WHERE username = %s", (username,))
            row = cur.fetchone()
        return row is not None and check_password_hash(row[0], password)

    with DATA_LOCK:
        users = load_users()
    return username in users and check_password_hash(users[username], password)


def get_admin_stats():
    """Return per-user message counts and latest message preview sorted by username."""
    if get_database_url():
        with db_cursor() as cur:
            cur.execute(
                """
                SELECT
                    u.username,
                    COUNT(m.id) AS message_count,
                    (
                        SELECT m2.content
                        FROM chat_messages m2
                        WHERE m2.username = u.username
                        ORDER BY m2.id DESC
                        LIMIT 1
                    ) AS latest_content
                FROM users u
                LEFT JOIN chat_messages m ON m.username = u.username
                GROUP BY u.username
                ORDER BY u.username ASC
                """
            )
            rows = cur.fetchall()
        return [
            {
                "username": row[0],
                "message_count": int(row[1]),
                "latest": row[2] if row[2] is not None else "No chat yet",
            }
            for row in rows
        ]

    with DATA_LOCK:
        users = load_users()
        history = load_chat_history()

    stats = []
    for username in sorted(users):
        messages = history.get(username, [])
        latest = messages[-1]["content"] if messages else "No chat yet"
        stats.append({
            "username": username,
            "message_count": len(messages),
            "latest": latest,
        })
    return stats


def is_api_request():
    return request.path in {"/chat", "/history", "/memory/clear"} or request.is_json


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "username" not in session:
            if is_api_request():
                return jsonify({"reply": "Please log in first.", "error": "unauthorized"}), 401
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped_view


@app.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/")
@login_required
def home():
    return render_template("index.html", username=session["username"], is_admin=is_admin())


@app.after_request
def add_no_cache_headers(response):
    if response.content_type and response.content_type.startswith("text/html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

    return response


@app.route("/register", methods=["GET", "POST"])
def register():
    if "username" in session:
        return redirect(url_for("home"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not USERNAME_PATTERN.fullmatch(username):
            flash("Username must be 3-30 characters (letters, numbers, _, -, .).")
            return render_template("register.html")

        if len(password) < MIN_PASSWORD_LENGTH:
            flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")
            return render_template("register.html")

        if not register_user(username, password):
            flash("That username is already taken.")
            return render_template("register.html")

        session["username"] = username
        return redirect(url_for("home"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if "username" in session:
        return redirect(url_for("home"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if not username or not password:
            flash("Username and password are required.")
            return render_template("login.html")

        if verify_user_credentials(username, password):
            session["username"] = username
            return redirect(url_for("home"))

        flash("Invalid username or password.")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/memory/clear", methods=["POST"])
@login_required
def clear_memory():
    clear_user_history(session["username"])
    return jsonify({"status": "cleared"})


@app.route("/history")
@login_required
def history():
    return jsonify({"messages": get_user_history()})


@app.route("/admin")
@login_required
def admin():
    if not is_admin():
        return redirect(url_for("home"))

    return render_template("admin.html", stats=get_admin_stats(), admin_username=session["username"])


@app.route("/admin/memory/clear", methods=["POST"])
@login_required
def admin_clear_memory():
    if not is_admin():
        return redirect(url_for("home"))

    username = request.form.get("username", "").strip()
    clear_user_history(username or None)
    if username:
        flash(f"Memory cleared for {username}.")
    else:
        flash("Memory cleared for all users.")

    return redirect(url_for("admin"))


@app.route("/chat", methods=["POST"])
@login_required
def chat():
    api_key = get_api_key()
    if not api_key:
        return jsonify({"reply": "OpenRouter API key is missing. Set OPENROUTER_API_KEY first."}), 500

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"reply": "Invalid JSON request body."}), 400

    raw_message = payload.get("message", "")
    user_message = raw_message.strip() if isinstance(raw_message, str) else ""
    if not user_message:
        return jsonify({"reply": "Please enter a message."}), 400

    if len(user_message) > MAX_MESSAGE_LENGTH:
        return jsonify({
            "reply": f"Message is too long. Please keep it under {MAX_MESSAGE_LENGTH} characters."
        }), 400

    messages = [{
        "role": "system",
        "content": (
            "You are Rizwan AI Model Chatbot. Be helpful, concise, and remember "
            "the recent chat context provided in this conversation."
        ),
    }]
    messages.extend(get_user_memory())
    messages.append({"role": "user", "content": user_message})

    referer = os.environ.get("APP_URL", "").strip() or request.host_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": referer,
        "X-Title": "Rizwan AI Model Chatbot",
    }

    data = {
        "model": get_model(),
        "messages": messages,
        "max_tokens": get_max_tokens(),
    }

    response = None
    try:
        with requests.Session() as client:
            client.trust_env = False
            response = client.post(API_URL, headers=headers, json=data, timeout=30)
            response.raise_for_status()
            result = response.json()

        choices = result.get("choices") or []
        first_choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        message_obj = first_choice.get("message") or {}
        reply = (message_obj.get("content") or "").strip() if isinstance(message_obj, dict) else ""

        if not reply:
            return jsonify({"reply": "OpenRouter returned an empty response. Please try again."}), 502

        save_user_exchange(session["username"], user_message, reply)
        return jsonify({"reply": reply})

    except requests.exceptions.Timeout:
        return jsonify({"reply": "Request timed out while contacting OpenRouter. Please try again."}), 504

    except requests.exceptions.HTTPError as err:
        resp = err.response or response
        status_code = resp.status_code if resp is not None else 502
        error_message = "Unexpected HTTP error from OpenRouter."
        if resp is not None:
            try:
                error_body = resp.json()
                if isinstance(error_body, dict):
                    err_obj = error_body.get("error")
                    if isinstance(err_obj, dict):
                        error_message = err_obj.get("message") or resp.text
                    else:
                        error_message = str(err_obj or resp.text)
                else:
                    error_message = resp.text
            except ValueError:
                error_message = resp.text

        return jsonify({
            "reply": f"OpenRouter error {status_code}: {error_message}"
        }), status_code

    except requests.exceptions.RequestException as err:
        app.logger.warning("OpenRouter connection error: %s", err)
        return jsonify({"reply": "Could not connect to OpenRouter. Please check your internet connection."}), 502

    except Exception:
        app.logger.exception("Unexpected error in /chat")
        return jsonify({"reply": "An unexpected server error occurred."}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)
