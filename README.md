# 内网设备补地址 · DNS 解析等待演练台

用 **Flask 演练页 + dnslib 本地权威源** 模拟“内网设备刚补了地址，网管想查清终端还要等多久才能解析”。
后端解析缓存对 A/AAAA 做正/负缓存、按名字与类型区分否定作用域、对同名同类并发做单飞合并；
所有回源都是发往 dnslib 权威源的**真实 DNS/UDP 报文**（不是 mock），页面展示答复、耗时、
负缓存剩余时间与回源次数/日志。

## 架构与数据流

```
浏览器 (index.html + app.js)
   │  ① 单次查询 / 浏览器 Promise.all 并发 N 次 / 向导按钮
   ▼
Flask Web (web/app.py, gunicorn gthread 单 worker 多线程)
   │  /api/query → web/resolver.py
   │     · 正缓存 (name,type) / 名字级负缓存 (name) / 类型级负缓存 (name,type)
   │     · 单飞 _Flight：同名同类并发未命中只放 1 个 leader 回源
   │     · 超时/失败不写缓存，下次可重试
   ▼
web/dns_client.py  ── 真实 DNS 查询报文 (UDP) ──▶  authoritative/dns_authoritative.py
                                                      │  dnslib DNSServer (ThreadingMixIn)
                                                      │  A/AAAA 应答 / NXDOMAIN+SOA / NODATA+SOA
                                                      ▼
                                              内存配置 ConfigStore（A/AAAA、延迟、TTL）
   配置改单：浏览器 → Flask PUT /api/source/config → 权威源 HTTP 控制口 (:8081)
```

| 组件 | 文件 | 说明 |
| --- | --- | --- |
| 权威 DNS 源 | `authoritative/dns_authoritative.py` | dnslib 实现的权威服务器：UDP 53（容器内）；同进程起 HTTP 控制 API（8081）改 A/AAAA、延迟、负/正 TTL；配置校验（IPv4/IPv6、范围、域名合法性） |
| Web 后端 | `web/app.py` | Flask 路由：页面、查询、并发扇出、缓存/统计、源配置代理、健康检查 |
| 解析缓存/单飞 | `web/resolver.py` | 三类缓存键、monotonic TTL、`_Flight` Event 单飞、回源计数与环形日志 |
| DNS 客户端 | `web/dns_client.py` | socket + dnslib 编解码真实报文；解析答复与 SOA 负 TTL；超时异常 |
| 演练页面 | `web/templates/index.html`、`web/static/app.js`、`web/static/styles.css` | 配置编辑器、查询/并发、结果卡倒计时、缓存表、回源日志、五步演练向导、超时演练 |
| 编排 | `docker-compose.yml`、两个 `Dockerfile`、`requirements.txt` | `docker compose up --build` 一键启动 |
| 自测 | `tests/selftest.py`、`tests/jsdom_smoke.mjs`、`scripts/run_local.sh` | 50 项端到端断言；jsdom DOM 冒烟；无 Docker 本地启动脚本 |

## 缓存语义（与需求逐条对应）

1. **名字不存在 → NXDOMAIN，两类查询共用负缓存**：上游 rcode=3 时只写一条
   `NEG-NAME <name>`（键里没有 qtype）。之后该名字的 A 与 AAAA 都命中同一条。
2. **仅缺某类记录 → NODATA，否定只对该类有效**：NOERROR 但无所请求类型答案时写
   `NEG-TYPE <name> <qtype>`；另一类型若有记录，仍会正常回源拿到答案。
3. **同名同类并发未命中只回源一次**：缓存查找与在途注册在同一把锁内完成；
   第一个请求成为 leader 发 DNS，其余请求等待同一个 `threading.Event` 并复用结果
   （响应 `served_from="coalesced"`）。leader 成功后先写缓存再摘 flight，
   因此“刚好晚到”的请求会命中缓存而不会发起第二次回源。
4. **改源不重置旧负缓存**：TTL 在条目写入瞬间由应答 SOA 的
   `min(SOA RR TTL, SOA minimum)` 确定，到期时刻基于 `time.monotonic()` 固化；
   之后修改权威源的记录或 `negative_ttl` 都不影响旧条目，过期后下一次查询才重新回源。
5. **超时本次失败、下次可重试**：UDP `recvfrom` 超时抛 `UpstreamTimeout`，
   接口返回 `ok:false / error.type=timeout`，计入失败与回源日志，**不写任何缓存**、
   摘除 flight 并唤醒合并等待者；随后的新请求会重新回源。并发超时同样只回源一次、
   等待者共享失败。

页面每个查询响应包含：答复（类型/地址/TTL）、`elapsed_ms`（本请求总耗时，
合并等待者含等待时间）、`upstream_ms`（真实 DNS 往返）、`remaining_ms` 与
`ttl_original_s`（负/正缓存剩余）、`upstream_count`（进程累计真实回源次数）、
`upstream_invoked`、`served_from`、`cache_kind`、`negative_scope`。

## 快速开始

### 方式一：Docker Compose（题目要求）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- Web 页面：宿主 `http://localhost:8000`
- 权威 DNS 直测端口：宿主 `127.0.0.1:5353/udp → 容器 53/udp`
  ```bash
  dig @127.0.0.1 -p 5353 device.lan A
  dig @127.0.0.1 -p 5353 v4only.lan AAAA
  ```
- 权威控制 API：仅绑定宿主 `127.0.0.1:8081`（配置下发统一走 Web 代理，避免跨域）
- Web 以 `gunicorn -k gthread -w 1 --threads 16` 运行：**单 worker** 保证缓存与
  单飞状态在同一进程共享，多线程承载页面并发。
- 两个服务都带 healthcheck，Web 等待 `auth` 健康后启动。

> 演练用回源超时为 2s（Compose 环境变量 `DNS_TIMEOUT`）；页面“模拟回源超时”
> 会把权威延迟设为 3000ms。

### 方式二：无 Docker 本地直跑（自测环境实际使用）

需要 Python 3.11+ 与依赖 `flask dnslib gunicorn`（可选 `pyyaml` 校验 compose）：

```bash
python3 -m pip install --target=.pylibs flask dnslib gunicorn
bash scripts/run_local.sh
# 等价于：
#   PYTHONPATH=.pylibs python3 authoritative/dns_authoritative.py   # :5353/udp :8081
#   AUTH_DNS_HOST=127.0.0.1 AUTH_DNS_PORT=5353 \
#   AUTH_CTRL_URL=http://127.0.0.1:8081 DNS_TIMEOUT=2.0 \
#   PYTHONPATH=.pylibs python3 web/app.py                            # :8000
```

本机系统 Python 若缺少 pip/venv（Debian 精简镜像常见），可用官方
`get-pip.py` 配合可写 `HOME` 引导后再 `pip install --target`，本仓库自测即如此。

## 页面导览与推荐演练顺序

1. **演练脚本卡片**：五步向导一键串起完整故事——
   ① 写入初始源（`device.lan` 不存在、负 TTL 8s、延迟 250ms）；
   ② 查 `device.lan A` 看到 NXDOMAIN 与名字级负缓存倒计时；
   ③ 先清缓存再并发 6 次，验证 Δ回源=1、1 leader + 5 合并；
   ④ 在源中补 `A=10.30.0.21` 并应用（不清缓存），立刻再查仍命中旧负缓存
   （实测剩余从 8.0s 降到 5.7s，未被新配置重置）；
   ⑤ 每秒轮询直到原 TTL 到期，自动回源拿到 `10.30.0.21`。
   下方还有“超时演练”：延迟 3000ms 查询 `timeout-demo.lan` 报超时失败，
   恢复延迟后重试成功。
2. **权威源配置卡片**：表格编辑任意域名的 A/AAAA（逗号分隔多地址）、
   延迟 ms、负缓存 TTL、记录 TTL；“应用配置到权威源”经 Web 代理下发并做服务端校验；
   可载入内置示例/重新拉取。
3. **查询卡片**：A/AAAA 分段切换、单次查询、自定义并发数的浏览器真实并发、
   A+AAAA 并行；结果卡含答复徽章、rcode/来源/作用域徽章、四项指标与倒计时进度条。
4. **缓存表**：每秒刷新，列出每条正/名字级负/类型级负缓存的键、答复、
   剩余 TTL 进度与语义；可手动清空。
5. **回源统计与日志**：累计回源/成功/失败/缓存条目数，以及最近 120 条
   回源日志（时间、名字、类型、结果、真实耗时、详情），每秒刷新；可重置。

## HTTP API 摘要

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| `GET` | `/` | 演练页 |
| `GET` | `/api/health` | Web/权威控制可达性、端点、超时、计数 |
| `GET`/`PUT` | `/api/source/config` | 读取/更新权威源配置（PUT 透传校验结果） |
| `GET` | `/api/source/defaults` | 内置示例配置 |
| `POST` | `/api/query` | `{name, type:"A"\|"AAAA"}` → 完整查询响应 |
| `POST` | `/api/query/burst` | `{name,type,concurrency}` 服务端线程扇出，返回每条结果与 `upstream_delta` |
| `GET` | `/api/cache` | 缓存快照（含 remaining_ms）+ 统计 |
| `POST` | `/api/cache/clear` | 清空缓存 |
| `GET` | `/api/stats` | 计数 + 回源日志 |
| `POST` | `/api/stats/reset` | 重置计数与日志 |

## 自测与实测结果（2026-12-05，本工作沙箱）

环境：当前沙箱本身是容器且**无 docker CLI / 无 `/var/run/docker.sock`**，
故未能在此执行 `docker compose up`；改用与镜像相同的依赖版本
（Flask 3.1.3、dnslib 0.9.26、gunicorn 27.0.1，Python 3.11.2）在本机起服务，
并用与 `web/Dockerfile` 完全一致的 gunicorn 参数（`-k gthread -w 1 --threads 16`）
在 8001 端口复验。`docker-compose.yml` 已通过 YAML 解析与结构核对。

### 自动化端到端 `tests/selftest.py`（真实 HTTP + 真实 DNS）

- 对 Flask 开发服务器（:8000）：**PASS=50 FAIL=0**（日志 `/tmp/dns-drill/selftest-run1.log`）
- 对 Gunicorn gthread（:8001，等同容器 CMD）：**PASS=50 FAIL=0**（`selftest-run2-gunicorn.log`）
- 全部代码定稿、前端忙碌复位修复后，重启最终 Flask 再跑一次：**PASS=50 FAIL=0**（`selftest-run3-final.log`）

覆盖并实测到的关键数据：

| 场景 | 实测结果 |
| --- | --- |
| 正向 A/AAAA | A 返回 `10.77.0.11/12`（TTL 60），首查 `served_from=upstream` 计数 1、UDP 往返约 1.7ms；二次命中缓存剩余 ~59998ms；AAAA 独立回源返回 `fd00:77::11`，计数 2 |
| NXDOMAIN 共享负缓存 | `nx-*.lan A` → rcode 3、`neg-name`、剩余 3000ms；立即查 AAAA → `cache/neg-name`、计数仍 1、剩余 2998.5ms；缓存中该名字仅 1 条 `NEG-NAME` |
| 同名同类并发单飞（NXDOMAIN，延迟 400ms，6 并发 + Barrier） | 6 个全部 NXDOMAIN；`upstream_invoked=1`、`coalesced=5`；统计 attempts 增量=1；并发墙钟 **412ms**（串行需 ~2.4s）；随后 AAAA 直接命中共享负缓存 |
| NODATA 类型级 | `v4only-*.lan AAAA` → NOERROR 空答案、`neg-type` 剩余 3000ms；重复命中计数不增；同名字 A 正常回源返回两个 IPv4、计数 2；缓存同时存在 `NEG-TYPE(AAAA)` 与 `POS(A)` |
| NODATA 并发单飞（5 并发 AAAA，延迟 300ms） | 5 条全为类型级否定，leader=1、attempts=1 |
| 改源不重置负 TTL | 原负 TTL=2s：`rem1=2000ms`；随后把源 `negative_ttl` 改成 **60** 并补 `mut-*.lan A=10.20.7.77`；立刻查询仍命中旧 `neg-name`，`rem2=1995ms`（<5000，未被 60s 重置），A/AAAA 计数均为 1；等待 2.6s 后查询 → 真实回源拿到 `10.20.7.77`，计数 2 |
| 超时失败/不缓存/可重试 | 权威延迟 3000ms、客户端超时 2.0s：查询在 **2002ms** 返回 `ok=false, error.type=timeout`（墙钟 2005ms）；attempts=1/failures=1；缓存中无该名字；恢复延迟 0 后重试成功 `10.99.0.9`，计数 3 |
| 超时并发单飞 | 4 并发查询慢名字：全部失败；仅 1 个 leader 回源、3 个 `coalesced` 共享失败；attempts=2、failures=2 |
| 服务端 burst API | 5 并发 `POST /api/query/burst` → 5 条结果、`upstream_delta=1` |
| 直连权威端口（绕过 HTTP） | 用 dnslib 客户端直打 `127.0.0.1:5353`：A/AAAA/NXDOMAIN 报文与 SOA `minimum=3` 全部符合预期 |
| 页面与静态资源 | `/`、`/static/app.js`、`/static/styles.css` 均 200；`node --check app.js` 通过；Jinja 模板独立渲染通过 |

### DOM 级冒烟 `tests/jsdom_smoke.mjs`（jsdom 24 实际执行 app.js，fetch 转发真实后端）

最终轮 **26 项断言全部 PASS、0 页面运行时错误**（`/tmp/dns-drill/jsdom-smoke-final.log`），包括：
配置表渲染 4 行、健康药丸、单次查询渲染真实地址、3 并发新名字 Δ=1（leader 1/合并 2）、
并发结束后“处理中”指示正确复位、向导步骤 1→2→3（6 并发 Δ=1，leader 1/合并 5）、
步骤 4 补地址后仍命中名字级负缓存（实测剩余 5.7s）、步骤 5 倒计时结束自动回源得到
`10.30.0.21`。

权威源与 Web 日志（`/tmp/dns-drill/auth.log`、`web.log`、`gunicorn.log`）显示每次回源的
真实 DNS Request/Reply 与配置更新，测试全程无 traceback（超时后权威源在延迟结束时
补发应答到已关闭的客户端端口，dnslib 线程模型下未产生错误日志）。

## 核对改动

- 新增文件（`git status` 中为未跟踪，未执行 commit——按约定等用户明确要求再提交）：
  `docker-compose.yml`、`.gitignore`、`authoritative/`（Dockerfile、requirements、dns_authoritative.py、.dockerignore）、
  `web/`（Dockerfile、requirements、app.py、resolver.py、dns_client.py、.dockerignore、templates/index.html、static/app.js、static/styles.css）、
  `tests/selftest.py`、`tests/jsdom_smoke.mjs`、`scripts/run_local.sh`、本 README。
- 已做核对：全部 Python 文件 `py_compile` 通过；`app.js` 与冒烟脚本 `node --check` 通过；
  compose YAML 解析通过；Jinja 模板渲染通过；上述两套自测与 DOM 冒烟全绿。
- 本地自测产生的 `.pylibs/`、`.home/`、`__pycache__/` 均已在 `.gitignore` 忽略。

## 余项与限制

1. **未在本沙箱实际 `docker compose up`**：环境无 Docker CLI/daemon/socket（任务环境本身是
   容器）。Compose 与 Dockerfile 仅做了 YAML/语法核对，运行时行为由等价的本地进程与
   相同 gunicorn 命令+两套 50 项自测覆盖。在装有 Docker 的主机上执行
   `docker compose up --build` 即可；首次构建需联网拉 `python:3.12-slim` 与 PyPI 依赖。
2. jsdom 是 DOM 模拟而非真实浏览器内核；它真实执行了前端脚本与点击/fetch 链路且无报错，
   但建议在真实浏览器中再点一遍五步向导做最终目视确认（页面为纯原生 JS，无构建步骤）。
3. 缓存与单飞是**单进程内存态**：Compose 刻意固定 `web` 单 worker；若改为多 worker/多副本，
   各进程缓存与 flight 不共享，需要引入 Redis 等共享层（当前演练不需要）。
4. 权威源配置保存在进程内存，容器重建后回到 `DEFAULT_CONFIG`；如需持久化可挂载卷并让
   控制接口读写文件。
5. 仅实现 A/AAAA 两类查询；其它 qtype 返回带 SOA 的空 NOERROR。控制 API 无鉴权，
   且 Compose 中 8081 仅发布到 `127.0.0.1`；请勿把该演练服务暴露到不可信网络。
6. 测试用例中的域名带时间戳后缀以避免重复运行互相干扰；页面向导使用固定的
   `device.lan` 等名字，重复演练时可用“清空缓存”或重新执行步骤 1 复位。
