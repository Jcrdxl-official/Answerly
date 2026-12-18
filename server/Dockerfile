FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ENV RELAY_TASK_TIMEOUT_SECONDS=120
ENV RELAY_ADMIN_USERNAME=admin
ENV RELAY_ADMIN_PASSWORD=dev-admin-password

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
