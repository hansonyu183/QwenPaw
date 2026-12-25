# 集成测试

[English](README.md)

通过真实子进程对 QwenPaw FastAPI 应用做端到端的 HTTP 冒烟测试。每个测试
文件拥有自己的 QwenPaw app 子进程,绑定随机端口,工作目录隔离 —— 不需要
任何真实的 API key 或外部服务。

---

## 运行

启动 pytest worker 前，先统一安装宿主与 CloudPaw 的依赖。生命周期测试虽然隔离了工作目录，但仍共享 Python 环境，不应在其他测试运行时补装依赖。

```bash
python -m pip install -e ".[dev,test,full]" -r plugins/bundle/cloudpaw/requirements.txt "setuptools<82"
```

```bash
# 全量
make test-integration
# 或直接:
pytest tests/integration/ --no-cov

# 按优先级(L3 必跑 / 每夜回归 / 全面契约)
pytest tests/integration/ -m p0 --no-cov   # L3 必跑冒烟
pytest tests/integration/ -m p1 --no-cov   # 每夜 / 合入回归
pytest tests/integration/ -m p2 --no-cov   # 异常路径与契约

# 单文件
pytest tests/integration/test_agents.py -v --no-cov

# 单用例
pytest tests/integration/test_agents.py::test_api_agents_list_create_get_delete -v --no-cov
```

测试串行执行(未在 `pytest-xdist` 下验证)。`--no-cov` 跳过父进程覆盖率;
子进程覆盖率见 [覆盖率](#覆盖率可选)。

---

## 优先级 marker

测试按 **用户视角的影响** 标记,而非技术复杂度。新增用例时先问自己:

> *"如果它挂了,用户还能正常发消息并收到回复吗?"*
> 能 → `p1` 或 `p2`;不能 → `p0`。

按[标记定义](../../pyproject.toml)选择优先级。[集合检查](../../.github/workflows/tests.yml)会报告漏标和冲突。

## 文件分布

在仓库根目录运行 `python -m pytest tests/integration --collect-only -q` 查看当前文件和用例。加 `-m p0`、`-m p1` 或 `-m p2` 可按优先级筛选。

## `app_server` 工作原理

`tests/integration/conftest.py::app_server` 是 **module-scoped** fixture:
每个测试文件得到自己的 QwenPaw app 子进程(随机端口),同一文件内的所有
用例共享该子进程。跨文件隔离通过重新拉起子进程 + 全新 tmp 目录实现。

**用例必须在文件内使用唯一的资源 id**(例如
`agent_id = "integ_<scope>_01"`)以避免共享子进程内的命名冲突 —— 当前
约定已经这样做了。

Fixture 行为:

- 启动前清理 11 个敏感环境变量(`OPENAI_API_KEY`、`DASHSCOPE_API_KEY`、
  各 IM token 等)
- 强制 `QWENPAW_AUTH_ENABLED=false` 与 `NO_PROXY=*`
- 通过 `socket.bind(0)` 分配空闲端口
- 轮询 `/api/version` 最长 60 秒作为就绪信号
- 关停时使用 **SIGINT**(不是 SIGTERM),让 uvicorn 的 atexit 钩子能正常
  flush(子进程覆盖率数据依赖这一点;SIGTERM 经常会跳过)
- HTTP 超时 **15 秒**,吸收冷启动延迟(例如 ACP getter 首次访问需要 4-5
  秒)

---

## 覆盖率(可选)

默认 `pytest --cov` 只看到测试进程本身,对真实 app 几乎零覆盖。要采集
**app 子进程**的覆盖率:

```bash
QWENPAW_INTEGRATION_COVERAGE=1 pytest tests/integration/ --no-cov
```

执行流程:

1. 在 `.integration_coverage/` 写入 coverage rcfile,使用 **绝对路径**
   `source=…/src/qwenpaw`
2. 每个子进程通过 `COVERAGE_PROCESS_START` 与 `COVERAGE_FILE` 注入
3. 会话结束后合并并行数据文件,生成
   `htmlcov-integration/index.html`

> ⚠️ 此模式必须传 `--no-cov` —— 否则 `pytest-cov` 会因为父进程接近零
> 覆盖率而触发 `fail_under=30` 阈值,直接 fail 整轮。

此流程**未在 `pytest-xdist` 下验证**。

---

## 添加新用例

1. **按业务子域选文件**(参考 [文件分布](#文件分布))或新建
   `test_<subdomain>.py`。
2. **标记优先级** 用 `p0` / `p1` / `p2`
   之一(参考 [优先级 marker](#优先级-marker))。
3. **使用唯一资源 id**(例如 `integ_<feature>_<seq>`)。
4. **文档化用例**,在函数顶部说明 purpose / flow / API endpoints。参考
   现有用例模板:

   ```python
   @pytest.mark.p1
   def test_my_feature_put_get_roundtrip(app_server) -> None:
       """Test purpose:
       - Verify ...

       Test flow:
       1. ...

       API endpoints:
       - PUT ...
       - GET ...
       """
   ```

5. **断言失败信息总是带 `app_server.logs_tail()`**,这样失败时能看到后端
   日志:

   ```python
   assert resp.status_code == 200, app_server.logs_tail()
   ```

---

## 已知约束

- **仅支持串行**:未在 `pytest-xdist` 下验证。
- **冷启动开销**:每个文件重新拉起 app 子进程(~4 秒 setup)。全量约 3
  分钟,P0 子集约 2 分钟。
- **不调真实 LLM**:消息测试走 `console` 通道,不触发模型 provider。
- **不打通真实通道 I/O**:只覆盖通道的配置层,IM webhook / long-poll
  路径不在范围内。
- **覆盖率模式仅单 worker**:`QWENPAW_INTEGRATION_COVERAGE=1` 不能与
  `pytest-xdist` 并用。
