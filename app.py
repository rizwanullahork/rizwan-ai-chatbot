import json
import os
import re
import secrets
import tempfile
import threading
from functools import wraps

import requests
from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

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

USERS_FILE = os.path.join(BASE_DIR, "users.json")
CHAT_HISTORY_FILE = os.path.join(BASE_DIR, "chat_history.json")
CHAT_MEMORY = {}
MAX_MEMORY_MESSAGES = 20
DATA_LOCK = threading.Lock()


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
    directory = os.path.dirname(path) or BASE_DIR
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
    with DATA_LOCK:
        history = load_chat_history()
        return list(history.get(username, []))


def save_user_exchange(username, user_message, reply):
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
    with DATA_LOCK:
        if username not in CHAT_MEMORY:
            history = load_chat_history()
            CHAT_MEMORY[username] = list(history.get(username, [])[-MAX_MEMORY_MESSAGES:])
        return list(CHAT_MEMORY[username])


def load_users():
    return load_json_file(USERS_FILE, {})


def save_users(users):
    save_json_file(USERS_FILE, users)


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

        with DATA_LOCK:
            users = load_users()
            if any(existing.lower() == username.lower() for existing in users):
                flash("That username is already taken.")
                return render_template("register.html")

            users[username] = generate_password_hash(password)
            save_users(users)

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

        with DATA_LOCK:
            users = load_users()

        if username in users and check_password_hash(users[username], password):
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
    username = session["username"]
    with DATA_LOCK:
        CHAT_MEMORY.pop(username, None)
        history = load_chat_history()
        history.pop(username, None)
        save_chat_history(history)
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

    return render_template("admin.html", stats=stats, admin_username=session["username"])


@app.route("/admin/memory/clear", methods=["POST"])
@login_required
def admin_clear_memory():
    if not is_admin():
        return redirect(url_for("home"))

    username = request.form.get("username", "").strip()
    with DATA_LOCK:
        history = load_chat_history()

        if username:
            CHAT_MEMORY.pop(username, None)
            history.pop(username, None)
            flash(f"Memory cleared for {username}.")
        else:
            CHAT_MEMORY.clear()
            history = {}
            flash("Memory cleared for all users.")

        save_chat_history(history)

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
