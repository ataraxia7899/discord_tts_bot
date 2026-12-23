FROM python:3.12-slim AS builder
WORKDIR /build
COPY requirements.txt .
RUN --mount=type=secret,id=ca_bundle,target=/tmp/ca.pem \
    if [ -f /tmp/ca.pem ]; then export PIP_CERT=/tmp/ca.pem; fi && \
    python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim
ENV PATH="/opt/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=builder /opt/venv /opt/venv
RUN useradd -m appuser && mkdir -p /app/data && chown appuser:appuser /app /app/data
WORKDIR /app
COPY --chown=appuser:appuser bot.py .
COPY --chown=appuser:appuser src/ src/
USER appuser
# imageio-ffmpeg가 제공하는 실행 파일과 런타임 의존성을 실제 실행 계정으로 검사합니다.
RUN python -c "import bot, subprocess, imageio_ffmpeg; subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-version'], check=True)"
CMD ["python", "bot.py"]
