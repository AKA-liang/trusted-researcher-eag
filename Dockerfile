FROM python:3.12-slim

ARG DEBIAN_MIRROR=https://repo.huaweicloud.com/debian
ARG DEBIAN_SECURITY_MIRROR=https://repo.huaweicloud.com/debian-security
ARG PYPI_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
ARG TESSERACT_LANGUAGE_PACKAGES="tesseract-ocr-ara tesseract-ocr-chi-sim tesseract-ocr-chi-tra tesseract-ocr-deu tesseract-ocr-eng tesseract-ocr-fra tesseract-ocr-heb tesseract-ocr-hin tesseract-ocr-ind tesseract-ocr-ita tesseract-ocr-jpn tesseract-ocr-kor tesseract-ocr-nld tesseract-ocr-pol tesseract-ocr-por tesseract-ocr-rus tesseract-ocr-spa tesseract-ocr-tha tesseract-ocr-tur tesseract-ocr-ukr tesseract-ocr-vie"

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
      ca-certificates ffmpeg fonts-noto-cjk libarchive13t64 libreoffice-calc libreoffice-impress \
      libreoffice-writer poppler-utils tesseract-ocr ${TESSERACT_LANGUAGE_PACKAGES} && \
    rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 app && \
    mkdir -p /models/whisper && \
    python -m pip install --no-cache-dir --retries 5 --index-url "${PYPI_INDEX_URL}" \
      ".[archives,legacy,media,pdf]" && \
    chown -R app:app /app /models/whisper

USER app

ENTRYPOINT ["python", "-m", "trusted_researcher.acquisition.bakeoff"]
CMD ["--help"]
