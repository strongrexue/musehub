# musehub 自带镜像：Python + Playwright + Chromium，不依赖 muse2api。
#
# 代码不打进镜像，运行时从宿主机只读挂载到 /work（start.sh 在里面），
# 改代码不用重新打镜像。镜像只提供运行环境。
# 依赖：
#   - curl：代理测试（_run_curl_proxy_test）用。
#   - Playwright + Chromium：派单浏览器引擎（pw_engine.py）。
#   - fastapi/uvicorn/requests：sender 服务与会话续签。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      curl ca-certificates libatomic1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
      "fastapi>=0.115" \
      "uvicorn[standard]>=0.32" \
      "pydantic>=2.9" \
      "requests>=2.32" \
      "python-multipart>=0.0.9" \
      "playwright==1.65.3"

# Playwright 自带 Chromium（含运行依赖）。--with-deps 会再 apt 装
# 一批系统库，构建时需要能访问 Debian 源与 Playwright CDN。
# 注意：playwright 的 node 驱动本身要 libatomic1，上面 apt 已先装好，
# 否则 install 还没跑起来就报缺库。
RUN playwright install chromium --with-deps

WORKDIR /work
CMD ["bash", "/work/start.sh"]
