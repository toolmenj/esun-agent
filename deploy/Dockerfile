# ESUN Agent 執行機映像。程式碼不包進映像：容器掛載主機上的 repo（git clone，固定在 main），
# 這樣 code_version（git commit）就是當天實際執行的版本，git pull 即更新。
# 映像只固定執行環境（Python 版本與套件）；套件版本在建置時凍結到 /opt/pip-freeze.txt，
# 12/2 資格審查要重放時用同一個映像（docker save 留存）才能逐位元重現。
FROM python:3.12.9-slim-bookworm

ENV TZ=Asia/Taipei \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# git：code_version 與每日紀錄 push；libgomp1：LightGBM；openssh-client：deploy key push；tzdata：容器時區
RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client tzdata ca-certificates libgomp1 \
 && rm -rf /var/lib/apt/lists/* \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && pip freeze > /opt/pip-freeze.txt

COPY deploy/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh

WORKDIR /app
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "tools/scheduler.py"]
