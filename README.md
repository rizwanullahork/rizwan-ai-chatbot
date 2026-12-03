# Rizwan AI Model Chatbot

A Flask-based AI chatbot web application powered by the OpenRouter API, featuring user authentication, persistent chat history, dark/light mode, voice input, and an admin panel.

## Features

- **User Authentication**: Register, login, and logout with hashed passwords (`werkzeug.security`).
- **OpenRouter Integration**: Configurable model and token limit via `.env`.
- **Conversation Memory**: Keeps the last 20 messages in context and saves full chat history to `chat_history.json`.
- **Voice Input**: Browser speech-to-text microphone support (Web Speech API).
- **Dark / Light Theme**: Saved in browser `localStorage`.
- **Admin Panel**: View user message counts and clear chat history per user or for all users (`/admin`).

## Run Locally (Windows PowerShell)

1. Activate the virtual environment (or create one if missing):
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

2. Configure environment variables:
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` and set your `OPENROUTER_API_KEY` and a strong `FLASK_SECRET_KEY`.

3. Start the server:
   ```powershell
   .\venv\Scripts\python.exe app.py
   ```
   Or with debug mode enabled:
   ```powershell
   $env:FLASK_DEBUG="1"; .\venv\Scripts\python.exe app.py
   ```

4. Open in browser:
   `http://127.0.0.1:5001` (or `http://localhost:5001`).

## Run Locally (Linux / macOS)

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python app.py
```

## Health Check

`GET /health` returns `{"status": "ok"}`.
