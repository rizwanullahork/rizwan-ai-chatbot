# Deploy Online

This Flask app is ready for platforms like Render, Railway, or Heroku-style hosts.

Required environment variables:

```env
OPENROUTER_API_KEY=your-openrouter-key
OPENROUTER_MODEL=openrouter/owl-alpha
OPENROUTER_MAX_TOKENS=800
ADMIN_USERNAME=Rizwan
FLASK_SECRET_KEY=your-long-random-secret
```

Start command (`Procfile`):

```bash
gunicorn --workers 1 --threads 4 --bind 0.0.0.0:${PORT:-5001} app:app
```

Notes:

- Recent conversation memory is cached in RAM (up to 20 messages) and persisted to `chat_history.json`.
- Using `--workers 1 --threads 4` keeps in-memory chat state consistent across requests.
- `users.json` and `chat_history.json` use local file storage. On ephemeral hosts (like free Render/Heroku dynos), local files reset on redeploy or restart unless a persistent disk or database is attached.
