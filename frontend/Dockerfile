# EventPass frontend: static site served by unprivileged nginx (uid 101, port 8080).
FROM nginxinc/nginx-unprivileged:1.27-alpine
LABEL org.opencontainers.image.title="eventpass-frontend" org.opencontainers.image.version="1.0.0"
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY public/ /usr/share/nginx/html/
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=3 CMD ["wget", "-qO-", "http://127.0.0.1:8080/healthz"]
