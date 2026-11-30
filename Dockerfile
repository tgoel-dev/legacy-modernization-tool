FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY instructions ./instructions
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "app.main", "watch"]
