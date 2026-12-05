FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Include every top-level runtime module, including feedback and redaction.
COPY *.py ./
COPY domain ./domain/
COPY certs/russian_trusted_root_ca.pem ./certs/
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
