FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/pugsley21/spudnik" \
      org.opencontainers.image.description="CouchPotato-style movie renamer with a web UI" \
      org.opencontainers.image.licenses="MIT"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ /app/
EXPOSE 5050
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:5050/', timeout=4)" || exit 1
CMD ["python", "/app/web.py"]
