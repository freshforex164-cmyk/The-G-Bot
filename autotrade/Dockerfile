FROM python:3.12-slim

WORKDIR /app
COPY autotrade/requirements.txt /app/autotrade/requirements.txt
RUN pip install --no-cache-dir -r /app/autotrade/requirements.txt

COPY . /app
EXPOSE 8080
CMD ["python", "-m", "autotrade.main"]
