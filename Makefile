# comm-radar — lệnh thường dùng. Trên tinphan-pc chỉ cần: make check && make up
.PHONY: test test-core test-py test-js lint check build up down logs ps backup

test: test-core test-py test-js

test-core:
	cd core && .venv/bin/python -m pytest -q

test-py:
	cd connectors && .venv/bin/python -m pytest -q

test-js:
	cd connectors/jscommon && npm test --silent
	cd connectors/whatsapp && npm test --silent
	cd connectors/zalo && npm test --silent

lint:
	connectors/.venv/bin/python -m pyflakes core/comm_radar core/tests connectors/pycommon connectors/telegram connectors/gmail connectors/viber deploy/stage_data.py deploy/check_readonly.py
	for f in deploy/*.sh; do bash -n "$$f" || exit 1; done
	@if command -v shellcheck >/dev/null; then shellcheck -x deploy/*.sh; else echo "(bỏ qua shellcheck: chưa cài)"; fi

# Kiểm tra trước khi build/deploy: connector chỉ đọc + compose hợp lệ + .env không lộ quyền
check:
	bash deploy/check_readonly.sh
	@if [ -f .env ]; then \
	  docker compose config -q || exit 1; echo "✓ docker-compose.yml + .env hợp lệ"; \
	  perm=$$(stat -c %a .env); [ "$$perm" = 600 ] || { echo "✗ .env đang quyền $$perm — chạy: chmod 600 .env"; exit 1; }; \
	else echo "(chưa có .env — bỏ qua kiểm tra compose)"; fi

build: check
	docker compose build

up: build
	mkdir -p data/core data/telegram data/whatsapp data/zalo data/gmail data/gmail2
	chmod 700 data data/core data/telegram data/whatsapp data/zalo data/gmail data/gmail2
	docker compose up -d
	docker compose ps

down:
	docker compose down

logs:
	docker compose logs -f --tail 100

ps:
	docker compose ps

backup:
	deploy/backup.sh
