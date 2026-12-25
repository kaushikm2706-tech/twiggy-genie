# Works on Hugging Face Spaces (Docker SDK, port 7860), Render, Railway, Fly.io.
FROM python:3.13-slim
RUN useradd -m -u 1000 app
WORKDIR /home/app/src
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=app:app . .
USER app
ENV PORT=7860 \
    TWIGGY_DB_PATH=/tmp/twiggy.db \
    PYTHONUNBUFFERED=1
EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:%s/healthz'%os.environ.get('PORT','7860'))"
CMD ["sh", "-c", "uvicorn app.main:asgi --host 0.0.0.0 --port ${PORT}"]
