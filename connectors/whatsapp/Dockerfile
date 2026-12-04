# Connector whatsapp (Node) — build context là thư mục connectors/ (cần jscommon = radar-link).
FROM node:24-slim
ENV HOME=/tmp
ENV NODE_ENV=production NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false
WORKDIR /app
COPY jscommon/package.json jscommon/link.js ./jscommon/
COPY whatsapp/package.json whatsapp/package-lock.json ./whatsapp/
# --ignore-scripts: không chạy script cài đặt của gói bên thứ ba (đã kiểm: chỉ là kiểm tra phiên bản)
RUN cd whatsapp && npm ci --omit=dev --ignore-scripts && npm cache clean --force
COPY whatsapp/src ./whatsapp/src
WORKDIR /app/whatsapp
CMD ["node", "src/main.js"]
