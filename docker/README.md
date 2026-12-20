# dsone 飞牛 NAS 部署包

## NAS 上的最终目录结构（把整个 dsone 项目同步过去）

    /vol1/1000/docker/dsone/          ← 项目根
    ├── app/                          ← 源码
    ├── requirements.txt
    ├── main.py
    ├── models/
    │   └── voice/                    ← 743MB 语音模型（从 PC 拷）
    └── docker/
        ├── Dockerfile
        ├── docker-compose.yml
        ├── config.json               ← 首次启动前放到数据卷
        ├── mcp_server.py
        └── README.md

## 步骤

1. 同步源码到 NAS（Samba 共享或 rsync）：
   app/、requirements.txt、main.py、models/voice/、docker/
   models/voice 743MB 建议 rsync 或分卷拷

2. 首次启动前把 config.json 放进数据卷：
   cd /vol1/1000/docker/dsone/docker
   docker compose up -d               # 先起容器（用默认配置）
   docker cp config.json dsone:/data/.dsone/config.json
   docker compose restart             # 重启加载安全配置

   或者：docker run --rm -v dsone-data:/data alpine sh -c "mkdir -p /data/.dsone"
   再用 Samba 把 config.json 拖进卷里

3. 构建并启动：
   docker compose up -d --build

4. 验证：
   curl http://127.0.0.1:4466/api/health
   浏览器：http://NAS_IP:4466/?token=guest-016cd3dcc638b911

## 注意

- 模型走 PC：http://192.168.2.14:5757/v1（config.json 已配好）
- webfetch allow_private=false：容器内 agent 抓不到 192.168.x.x，
  但 LLM 调用是代码直连不受该限制，正常
- 容器内 bash 是 OS 级沙箱：agent 只能看到容器文件系统 + /data 卷
- 升级：PC 上改完代码 → 重新同步 app/ 到 NAS → docker compose up -d --build
  数据卷（会话/记忆/配置）不受影响
- 换端口：改 docker-compose.yml 的 ports 左边（如 8081:4466）

## 镜像构建说明（为什么以前镜像里少了 static/）

- 构建上下文 = `docker/` 的上一级（项目根），Dockerfile 里 `COPY static ./static`
  是相对上下文解析的，**不是绝对路径**，本身没问题。
- 1Panel【镜像 → 构建】若直接选 `docker/Dockerfile`，上下文会被误设为 `docker/`，
  该目录下没有 `static/`，构建会失败或产物缺文件。
  正确做法：选「路径选择」指向项目根目录（`/vol1/1000/docker/dsone`），
  再在 dockerfile 字段填 `docker/Dockerfile`。
- 项目根已有 `.dockerignore`：只把 app/ static/ main.py/requirements.txt 送进构建上下文，
  models/（743MB）等不会参与构建，构建更快、镜像更小。
