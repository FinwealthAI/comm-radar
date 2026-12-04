# Connector zalo (Node) — build context là thư mục connectors/ (cần jscommon = radar-link).
FROM node:24-slim
ENV HOME=/tmp
ENV NODE_ENV=production NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false
WORKDIR /app
COPY jscommon/package.json jscommon/link.js ./jscommon/
COPY zalo/package.json zalo/package-lock.json ./zalo/
# --ignore-scripts: không chạy script cài đặt của gói bên thứ ba (đã kiểm: chỉ là kiểm tra phiên bản)
RUN cd zalo && npm ci --omit=dev --ignore-scripts && npm cache clean --force
COPY zalo/src ./zalo/src
WORKDIR /app/zalo
CMD ["node", "src/main.js"]
