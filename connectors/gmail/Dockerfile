# Connector Gmail (IMAP chỉ đọc) — build context là thư mục connectors/ (cần pycommon).
FROM python:3.12-slim
ENV HOME=/tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pycommon ./pycommon
COPY gmail/pyproject.toml ./gmail/
COPY gmail/gmail_connector ./gmail/gmail_connector
RUN pip install ./pycommon ./gmail && rm -rf /root/.cache
ENTRYPOINT ["comm-radar-gmail"]
CMD ["run"]
