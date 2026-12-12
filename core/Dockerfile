# comm-radar core — tiến trình DUY NHẤT ghi DB (SQLCipher). Chạy bằng docker-compose.yml ở gốc repo.
FROM python:3.12-slim
ENV HOME=/tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml constraints.txt ./
COPY comm_radar ./comm_radar
RUN pip install -c constraints.txt . && rm -rf /root/.cache
# Bộ phân loại chạy thử (tuỳ chọn, nặng ~1 GB): docker compose build --build-arg WITH_CLASSIFIER=1 core
# torch bản chỉ CPU (không kéo thư viện CUDA). Gói này không nằm trong constraints.txt.
ARG WITH_CLASSIFIER=0
RUN if [ "$WITH_CLASSIFIER" = "1" ]; then \
      pip install --index-url https://download.pytorch.org/whl/cpu torch \
      && pip install ".[classifier]" && rm -rf /root/.cache; \
    fi
ENTRYPOINT ["comm-radar"]
CMD ["serve"]
