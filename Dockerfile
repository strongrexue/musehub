# musehub 自带镜像：Python + Playwright + Chromium，不依赖第三方中转服务。
#
# 代码打进镜像（/work），朋友部署不用挂载代码目录；
# GitHub Actions 自动构建发布到 GHCR，升级靠 docker compose pull。
# 依赖：
#   - curl：代理测试（_run_curl_proxy_test）用。
#   - Playwright + Chromium：派单浏览器引擎（pw_engine.py）。
#   - fastapi/uvicorn/requests：sender 服务与会话续签。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl ca-certificates tzdata libatomic1 xvfb x11vnc novnc websockify xdotool \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
      "fastapi>=0.115" \
      "uvicorn[standard]>=0.32" \
      "pydantic>=2.9" \
      "requests>=2.32" \
      "python-multipart>=0.0.9" \
      "playwright==1.65.3" \
      "Pillow>=10" \
      "pywebpush>=2.0"

# Playwright 自带 Chromium（含运行依赖）。--with-deps 会再 apt 装
# 一批系统库，构建时需要能访问 Debian 源与 Playwright CDN。
# 注意：playwright 的 node 驱动本身要 libatomic1，上面 apt 已先装好，
# 否则 install 还没跑起来就报缺库。
RUN playwright install chromium --with-deps

# 协议侧车隔离 venv (一期): muse-cli 锁版, 不进主环境;
# 服务靠 PYTHONPATH 导入, 容器重启自动恢复。默认关, 缺失只回退浏览器。
COPY requirements-proto.txt /tmp/requirements-proto.txt
RUN python3 -m venv /opt/proto-venv \
    && /opt/proto-venv/bin/pip install --no-cache-dir -r /tmp/requirements-proto.txt
ENV PYTHONPATH=/opt/proto-venv/lib/python3.12/site-packages

# 听写转写隔离 venv: faster-whisper, 模型运行时下载到 /svcdata。
COPY requirements-asr.txt /tmp/requirements-asr.txt
RUN python3 -m venv /opt/asr-venv \
    && /opt/asr-venv/bin/pip install --no-cache-dir -r /tmp/requirements-asr.txt

WORKDIR /work
# 业务代码打进镜像：服务与后台（无领队包/常驻脚本模板）。
COPY admin.py admin_shell.py favicon_data.py pwa.py login_session.py mh_proxy.py \
     owner_send_service.py proto_sidecar.py pw_engine.py quota_probe.py \
     quota_service.py works_wall.py \
     memory_hub.py \
     private_chat.py vnc_login.py \
     five_files.py soul_modal.py ability_modal.py fleet_control.py fleet_extras.py global_proxy.py members_page.py chats_page.py approval_cards.py \
     scheduled_hub.py asr_service.py tts_service.py custom_avatar.py storage_guard.py push_service.py \
     auto_forward.py \
     requirements-proto.txt requirements-asr.txt start.sh /work/
CMD ["bash", "/work/start.sh"]
