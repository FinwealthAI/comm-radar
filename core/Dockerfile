# comm-radar core — tiến trình DUY NHẤT ghi DB (SQLCipher). Chạy bằng docker-compose.yml ở gốc repo.
FROM python:3.12-slim
ENV HOME=/tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml constraints.txt ./
COPY comm_radar ./comm_radar
RUN pip install -c constraints.txt . && rm -rf /root/.cache
ENTRYPOINT ["comm-radar"]
CMD ["serve"]
