FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py model_client.py intent_classifier.py read_policy.py stand_reads.py chat_scenarios.py ./
COPY contracts.py stand_client.py db.py sessions.py session_routes.py conversations.py ./
COPY domain ./domain/
COPY certs/russian_trusted_root_ca.pem ./certs/
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
