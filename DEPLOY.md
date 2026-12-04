# Deploy Online

This Flask app is ready for Vercel, Render, Railway, or Heroku-style hosts.

Required environment variables:

```env
OPENROUTER_API_KEY=your-openrouter-key
OPENROUTER_MODEL=openrouter/free
OPENROUTER_MAX_TOKENS=800
ADMIN_USERNAME=Rizwan
FLASK_SECRET_KEY=your-long-random-secret
```

## Deploying on Vercel (Recommended: with PostgreSQL)

Vercel's application directory is read-only and serverless instances do not share local disk or RAM.

1. In your Vercel project, go to **Storage** and connect a **PostgreSQL** database (e.g., Neon Postgres or Supabase). Vercel automatically injects `DATABASE_URL` / `POSTGRES_URL`.
2. In **Settings → Environment Variables**, add `OPENROUTER_API_KEY`, `FLASK_SECRET_KEY` (a long random secret so login sessions stay valid across serverless instances), and optionally `OPENROUTER_MODEL` and `ADMIN_USERNAME`.
3. Redeploy the project. Tables (`users` and `chat_messages`) are created automatically on first request.

*(If no `DATABASE_URL`/`POSTGRES_URL` is configured on a read-only host, the app falls back to `/tmp` for JSON storage so requests do not crash, but `/tmp` data is temporary and resets across cold starts.)*

## Deploying on Render / Railway / Heroku

Start command (`Procfile`):

```bash
gunicorn --workers 1 --threads 4 --bind 0.0.0.0:${PORT:-5001} app:app
```

Notes:

- When `DATABASE_URL` or `POSTGRES_URL` is set, users and chat history are stored in PostgreSQL.
- Without `DATABASE_URL`, `users.json` and `chat_history.json` use local file storage (`DATA_DIR` or the project directory), and recent conversation memory is cached in RAM (up to 20 messages).
- Using `--workers 1 --threads 4` keeps in-memory chat state consistent across requests when using local JSON storage.
