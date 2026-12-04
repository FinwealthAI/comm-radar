# Connector Telegram — build context là thư mục connectors/ (cần pycommon).
FROM python:3.12-slim
ENV HOME=/tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pycommon ./pycommon
COPY telegram/pyproject.toml telegram/constraints.txt ./telegram/
COPY telegram/tg_connector ./telegram/tg_connector
RUN pip install -c telegram/constraints.txt ./pycommon ./telegram && rm -rf /root/.cache
ENTRYPOINT ["comm-radar-telegram"]
CMD ["run"]
