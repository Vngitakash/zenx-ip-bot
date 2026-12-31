FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --no-create-home zenx \
    && mkdir -p /app/data && chown zenx /app/data
COPY *.py ./
USER zenx
CMD ["python", "bot.py"]
