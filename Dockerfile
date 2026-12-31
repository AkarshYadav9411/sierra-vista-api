FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sample.py main.py merge.py storage.py schema.sql admin.html ./
USER 10001
ENV PORT=8000
CMD ["sh","-c","exec python -m uvicorn main:app --host 0.0.0.0 --port $PORT --no-access-log --no-server-header"]
