FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY opsledger opsledger
RUN useradd --create-home app && mkdir /data && chown app /data
USER app
ENV SESSION_DIR=/data
EXPOSE 7860
# Hosts such as Render and Cloud Run choose the port through PORT. Hugging Face uses 7860.
CMD ["sh", "-c", "exec uvicorn opsledger.web:app --host 0.0.0.0 --port ${PORT:-7860}"]
