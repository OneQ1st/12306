# 依赖关系与分层解耦

## 1. 现状与问题

项目由 Vue Web/Electron 客户端、FastAPI 后端和 SQLite 组成。后端通过 HTTPX 访问12306，通过 APScheduler 调度任务，通过同步通知库发送消息。Electron 负责本地后端进程及地址发现，Web 则使用同源反向代理。

| 区域 | 主要依赖 | 原有耦合与本轮处理 |
| --- | --- | --- |
| `api/tasks.py` | FastAPI、Pydantic、SQLAlchemy、任务应用用例、运行时装配 | 原先接口内同时校验状态、操作事务、获取锁、调用调度器私有启停方法；启停取消流程已抽取 |
| `application/task_commands.py` | SQLAlchemy、ORM模型、`ports/task_runtime.py` | 集中任务控制规则与事务顺序；不依赖 FastAPI、APScheduler 或具体调度器 |
| `tasks/scheduler.py` | APScheduler、数据库、登录/查询/订单服务、通知、会话监控 | 仍是最大执行热点；新增运行时适配器，不改变原执行链 |
| `services/session_monitor.py` | 数据库、会话恢复、通知 | 仍兼具会话状态持久化、探测与提醒，暂未拆成仓储和应用用例 |
| `services/session_recovery.py` | HTTPX、独立上游端点配置 | 已移除对完整 LoginService 的导入；导入恢复逻辑不再顺带初始化登录、配置或密码模块 |
| `services/query_service.py` / `order_service.py` | HTTPX、纯领域值对象 | Station/TrainInfo 移到 domain；订单服务不再借用查询服务的类型 |
| `services/__init__.py` | importlib | 从同时导入所有服务改为惰性兼容导出，消除导入任一子模块即加载全部服务的隐式关联 |
| `frontend/src/api/index.js` | Axios、runtime、authStorage、HTTP工厂 | 保留端点门面；移出平台判断、存储细节、认证清理与跳转 |
| `frontend/src/main.js` | Vue、Pinia、Router、认证生命周期装配 | 显式连接401事件、Store清理与导航 |
| `frontend/src/views/CreateTask.vue` | 表单、Store、API | 暂未拆分大页面；修复查询响应契约 |

后端显式静态导入分析见 [dependency-report.json](dependency-report.json)。本轮快照为42个模块、76条模块间导入边，未发现多模块强连通分量。最大出边热点为 scheduler（12）、tasks API（8），最大入边热点为 database（10）、User（8）。这不是“完全解耦”的证明：统计不包含动态导入、隐式包初始化、前端依赖或运行时共享状态。

复现导入分析，不导入或启动应用：

```bash
python tools/dependency_report.py > docs/dependency-report.json
```

## 2. 已落地的边界

### 后端

```mermaid
flowchart TD
    API[任务 HTTP API] --> UC[application.TaskCommands]
    API -. 装配 .-> ADAPTER[SchedulerTaskRuntime]
    UC --> PORT[ports.TaskRuntime]
    ADAPTER -. 实现 .-> PORT
    ADAPTER --> SCHEDULER[TicketScheduler]
    UC --> ORM[SQLAlchemy / ORM / SQLite]
    SCHEDULER --> SERVICES[查询 / 订单 / 登录服务]
    SERVICES --> DOMAIN[domain.railway 值对象]
    RECOVERY[session_recovery] --> ENDPOINTS[infrastructure.railway.endpoints]
    RECOVERY --> HTTPX[HTTPX]
    LOGIN[LoginService] --> ENDPOINTS
```

`TaskRuntime` 约定调用者持有 `lifecycle_lock`；适配器的 `start_locked/stop_locked` 不重复获取同一把锁。TaskCommands 从任务归属检查开始持锁，覆盖状态校验、日志、数据库提交及运行时调用，保持既有并发语义。API 负责将 `TaskCommandError` 转换为原有 HTTP 状态和消息，未改变接口结构。

`SchedulerTaskRuntime` 是唯一新增的私有调度接口桥接位置。API 当前仍负责构造该适配器，不声称 API 已完全不依赖具体 scheduler 模块。应用错误保留 `status_code` 作为现有接口迁移兼容元数据，但不引用 HTTP 框架。

提交先于运行时调用；如果运行时调用失败，已提交的任务状态不自动回滚。这是原有行为，本轮未引入跨数据库/调度器的事务保证。人工核对标志、取消传播、锁顺序和原有启动/停止消息均保持。

`Station`、`TrainInfo` 是无服务、无数据库、无框架依赖的 dataclass。查询服务继续导出同名类型，避免旧导入路径和调用方被迫同时迁移。LoginService 也保留原端点类属性；恢复模块改为直接引用独立端点模块。

### 前端

```mermaid
flowchart TD
    MAIN[main.js 组合根] --> LIFECYCLE[authLifecycle]
    LIFECYCLE --> STORE[User Store]
    LIFECYCLE --> ROUTER[Router]
    LIFECYCLE -. 订阅401事件 .-> HTTP[httpClient]
    VIEWS[Views / Components] --> STORES[Stores]
    VIEWS --> API[api/index.js 兼容门面]
    STORES --> API
    API --> HTTP
    API --> RUNTIME[runtime 平台地址]
    API --> STORAGE[authStorage]
    HTTP --> AXIOS[Axios]
    HTTP --> STORAGE
    STORE --> STORAGE
    ROUTER --> STORAGE
```

HTTP层通过注入的 Axios、runtime 和 authStorage 工作，不导入 Router、Pinia 或组件，不修改 hash。只有 HTTP 401 发布认证失效事件，由组合根订阅后清理 Store 与持久化数据并跳转；并发跳转合并处理，支持取消订阅。

缓存会话状态为 invalid/pending/unknown、403、5xx、超时和网络异常均不发布401事件。监控缓存请求沿用15秒超时与 AbortSignal。传输错误规范化保留 `status` 和 `cause`；监控组件继续保留上次观测结果。此处的401是网站JWT失效，不是上游12306业务会话状态。

原存储键 `accessToken`、`currentUserId`、`currentUser`、`loginStatus_<id>` 不变；浏览器同源、开发代理与 Electron 的 HTTP/WebSocket 地址解析移到 runtime。API 门面名称及响应解包方式不变。

顺带修复两处已确认的接口缺口：task Store 对外导出原本已经实现的 `updateTask`；CreateTask 读取查询接口实际返回的 `trains`，而不是不存在的 `data`。

## 3. 验证与维护规则

```bash
# 后端功能及架构边界测试（不访问真实12306）
.venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
PYTHONPATH=backend .venv/bin/python -m unittest discover -s backend/tests -p test_scheduler_reliability.py -v

# 前端测试和Web构建；跳过Electron安装脚本，仅验证Web产物
cd frontend
npm ci --ignore-scripts --no-audit --no-fund
npm test
npm run build
```

本轮新增18项任务用例测试、10项架构/兼容测试、2项依赖报告工具测试、8项前端测试。原有77项后端通用测试及23项调度回归保留；最终后端107+23项、前端8项，合计138项通过。架构规则覆盖：domain仅标准库、application不依赖HTTP框架或具体scheduler、order类型依赖domain、recovery独立端点、API不调用scheduler私有方法、服务惰性导入兼容性。不是对全部遗留代码强加理想化规则。

CI现有Python 3.11/3.12矩阵继续跑所有后端测试，新增Node 20前端测试和生产构建。安装依赖时存在上游弃用提示，Vite仍提示Element Plus大块产物；本轮不把打包优化与架构迁移混在一起。Web构建通过不等于Electron安装包已验证。

## 4. 尚未完成的边界与后续顺序

1. TaskCommands目前仍直接依赖SQLAlchemy和ORM模型。下一轮可抽 `TaskRepository/UnitOfWork`，但必须保持持锁范围、提交顺序和已有运行时失败语义；不要把当前实现描述为纯领域应用层。
2. scheduler仍负责筛选、执行、日志与通知。按纯规则、执行编排、通知适配器逐步拆分；本轮没有更改订单执行、提交或轮询逻辑。
3. 用户API依然通过session_monitor触发会话恢复；监控仍由调度器挂载。下一轮拆Session应用用例、仓储和独立生命周期，保留条件UPDATE的会话代次保护。
4. 登录流程仍有DB、文件和进程内临时状态。先区分正式会话与扫码挑战，再逐步以数据库作为正式会话事实源，不在重构时批量清理现有会话文件。
5. CRUD API仍直接操作ORM；数据库CSV/JSON字符串字段仍暴露给前端。先增兼容DTO mapper，再考虑数据库迁移与统一数组契约。
6. CreateTask大组件、core.auth混合鉴权/令牌/数据库、全局查询客户端生命周期和同步通知阻塞问题仍待独立拆解。前端401旧请求覆盖新登录的竞争条件也需另增会话代次保护，不在本轮宣称已解决。

本轮不新增第三方依赖、不迁移数据库、不改线上部署配置；重构提交先保留在修复分支，验证与上线分开执行。
