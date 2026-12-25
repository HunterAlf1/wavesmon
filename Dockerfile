FROM python:3.12-slim
ARG GIT_SHA=unknown
ENV WAVESMON_VERSION=$GIT_SHA
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY wavesmon ./wavesmon
CMD ["python", "-m", "wavesmon", "/app/config.toml"]
