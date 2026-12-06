FROM node:22-bookworm-slim AS frontend
WORKDIR /ui
COPY app/ ./
ENV REACT_APP_AGENT_URL=/api/chat
RUN --mount=type=secret,id=build_ca,target=/etc/ssl/certs/ca-certificates.crt \
    NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt npm ci --no-audit --no-fund && \
    npm run build && rm -rf node_modules /root/.npm

FROM python:3.12-slim
WORKDIR /srv
COPY agent/requirements.txt ./requirements.txt
RUN --mount=type=secret,id=build_ca,target=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir -r requirements.txt
COPY --chown=10001:10001 . .
COPY --chown=10001:10001 --from=frontend /ui/build ./app/build
ENV PYTHONDONTWRITEBYTECODE=1 DATABASE_PATH=/data/agent.db CHAT_DIALOG_V2=1
EXPOSE 3000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3000/api/health', timeout=2).close()"
ENTRYPOINT ["python", "-m", "demo.entrypoint"]
CMD ["uvicorn", "demo.server:app", "--host", "0.0.0.0", "--port", "3000"]
