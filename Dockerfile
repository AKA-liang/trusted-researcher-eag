FROM python:3.12-slim

ARG DEBIAN_MIRROR=https://repo.huaweicloud.com/debian
ARG DEBIAN_SECURITY_MIRROR=https://repo.huaweicloud.com/debian-security
ARG PYPI_INDEX_URL=https://mirrors.aliyun.com/pypi/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TR_PDFTOPPM_EXECUTABLE=/usr/bin/pdftoppm \
    TR_TESSERACT_EXECUTABLE=/usr/bin/tesseract

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY evals ./evals

RUN sed -i \
      -e "s|http://deb.debian.org/debian-security|${DEBIAN_SECURITY_MIRROR}|g" \
      -e "s|http://deb.debian.org/debian|${DEBIAN_MIRROR}|g" \
      /etc/apt/sources.list.d/debian.sources && \
    apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=3 update && \
    apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=3 install -y --no-install-recommends \
      ca-certificates fonts-noto-cjk poppler-utils tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng && \
    rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 app && \
    python -m pip install --no-cache-dir --retries 5 --index-url "${PYPI_INDEX_URL}" ".[pdf]" && \
    chown -R app:app /app

USER app

ENTRYPOINT ["python", "-m", "trusted_researcher.acquisition.bakeoff"]
CMD ["--help"]
